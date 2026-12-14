// This extension page is the only polling context. Closing it stops all reads.
const localUrl = 'http://127.0.0.1:8765';
// Fixed failure codes the local worker may log; never product data or page text.
const STAGES = { tab: 'tab', redirect: 'redirect', load: 'load-timeout', identity: 'identity', query: 'query', expired: 'expired', size: 'too-large' };
let busy = false;

class StageError extends Error {
  constructor(stage) { super(stage); this.stage = stage; }
}

function samePage(actual, expected) {
  try {
    const a = new URL(actual), e = new URL(expected);
    return a.origin === e.origin && a.pathname === e.pathname;
  } catch { return false; }
}

// StockX server HTML carries only BreadcrumbList JSON-LD; the Product entry with
// the SKU is added during hydration, so wait for that exact Product, not any JSON-LD.
function pageHasProduct(productId) {
  return Array.from(document.scripts).filter(script => script.type === 'application/ld+json')
    .flatMap(script => { try { const value = JSON.parse(script.textContent); return Array.isArray(value) ? value : [value]; } catch { return []; } })
    .some(value => value && value['@type'] === 'Product' && value.sku === productId);
}

async function waitForProduct(tabId, job, { now = Date.now, sleep = ms => new Promise(resolve => setTimeout(resolve, ms)) } = {}) {
  const until = job.deadline_ms - 5000;  // Leave time for the two fixed queries.
  while (now() < until) {
    const tab = await chrome.tabs.get(tabId);
    if (tab.url && tab.url !== 'about:blank' && !samePage(tab.url, job.url)) throw new StageError(STAGES.redirect);
    if (tab.url && samePage(tab.url, job.url)) {
      try {
        const [result] = await chrome.scripting.executeScript({
          target: { tabId }, world: 'MAIN', func: pageHasProduct, args: [job.product_id],
        });
        if (result && result.result === true) return;
      } catch { /* Navigation may still be committing. */ }
    }
    await sleep(300);
  }
  throw new StageError(STAGES.load);
}

function validJob(job, now) {
  return job && typeof job.job_id === 'string' && typeof job.url === 'string' &&
    /^https:\/\/stockx\.com\/[a-z0-9][a-z0-9-]{1,200}$/.test(job.url) &&
    typeof job.product_id === 'string' && (job.variant_id === null || typeof job.variant_id === 'string') &&
    Number.isSafeInteger(job.deadline_ms) && job.deadline_ms > now;
}

async function readJob(job, { now = Date.now, sleep } = {}) {
  if (!validJob(job, now())) return { raw: null, stage: STAGES.expired };
  let tab;
  try {
    try {
      tab = await chrome.tabs.create({ url: job.url, active: false });
    } catch { throw new StageError(STAGES.tab); }
    await waitForProduct(tab.id, job, { now, sleep });
    if (now() >= job.deadline_ms - 2000) throw new StageError(STAGES.expired);
    let result;
    try {
      [result] = await chrome.scripting.executeScript({
        target: { tabId: tab.id }, world: 'MAIN', func: stockxMarketQuery,
        args: [{ product_id: job.product_id, variant_id: job.variant_id, deadline_ms: job.deadline_ms - 1000 }],
      });
    } catch { throw new StageError(STAGES.query); }
    if (!result || typeof result.result !== 'string') throw new StageError(STAGES.query);
    if (result.result.length > 200000) throw new StageError(STAGES.size);
    return { raw: JSON.parse(result.result), stage: null };
  } catch (error) {
    return { raw: null, stage: error instanceof StageError ? error.stage : STAGES.query };
  } finally {
    if (tab) await chrome.tabs.remove(tab.id).catch(() => {});
  }
}

function setStatus(text) {
  const node = document.getElementById('status');
  if (node) node.textContent = text;
}

async function prepareRunner(url) {
  const runnerUrl = chrome.runtime.getURL('runner.html');
  const recoveryUrl = runnerUrl + '?recover=1';
  if (url !== recoveryUrl) return true;
  const current = await chrome.tabs.getCurrent();
  if (!current) return true;
  // A recovery tab is fresh. Retire only previous tabs of this exact reader,
  // including a discarded tab restored by Chrome's session startup.
  const tabs = await chrome.tabs.query({});
  const old = tabs.filter(tab => tab.id !== current.id && (tab.url === runnerUrl || tab.url === recoveryUrl));
  if (old.some(tab => tab.url === recoveryUrl && tab.id > current.id)) {
    await chrome.tabs.remove(current.id).catch(() => {});
    return false;
  }
  if (old.some(tab => tab.pinned)) await chrome.tabs.update(current.id, { pinned: true }).catch(() => {});
  await Promise.allSettled(old.map(tab => chrome.tabs.remove(tab.id)));
  return true;
}

async function poll() {
  if (busy) return;
  busy = true;
  try {
    const response = await fetch(localUrl + '/next', { cache: 'no-store',
      headers: { 'X-InventoryIQ-Extension-ID': chrome.runtime.id } });
    if (response.status === 204) {
      setStatus('Connected. Waiting for a scan.');
    } else if (response.ok) {
      const job = await response.json();
      setStatus('Reading Seller View for a scan…');
      const { raw, stage } = await readJob(job);
      const body = stage ? { job_id: job.job_id, raw: null, stage } : { job_id: job.job_id, raw };
      await fetch(localUrl + '/result', {
        method: 'POST', headers: { 'Content-Type': 'application/json',
          'X-InventoryIQ-Extension-ID': chrome.runtime.id },
        body: JSON.stringify(body),
      });
      setStatus(raw ? 'Market response sent for identity and sales validation.' : 'Seller View is unavailable for this scan (' + stage + ').');
    } else {
      setStatus('Local worker rejected this extension. Check its extension ID.');
    }
  } catch {
    setStatus('Local worker is offline. Start it on this PC.');
  } finally {
    busy = false;
    setTimeout(poll, 1000);
  }
}

if (typeof module === 'object' && module.exports) {
  module.exports = { STAGES, samePage, pageHasProduct, waitForProduct, readJob, validJob, prepareRunner };
} else {
  prepareRunner(location.href).catch(() => true).then(ready => { if (ready) poll(); });
}
