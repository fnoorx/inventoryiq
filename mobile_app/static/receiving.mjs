const RECEIPT_KEY = 'inventoryiq-test-receiving-request';
const RETRY_KEY = 'inventoryiq-test-receiving-sheet-retry';
const REQUEST_ID = /^[0-9a-f]{32}$/;

export function exactInventoryId(value) {
  const id = String(value || '').trim().toUpperCase();
  if (id.length > 100 || !/^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/.test(id) || id === 'INV-000000') {
    throw new Error('Choose a product.');
  }
  return id;
}

function validId(value) {
  return typeof value === 'string' && value.length <= 100 &&
    /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/.test(value) && value !== 'INV-000000';
}

async function reply(response) {
  if (response.status === 401) throw new Error('Sign in again to continue.');
  if (response.redirected || !response.headers.get('content-type')?.includes('application/json')) {
    throw new Error('No reply. Try again.');
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error('Unreadable reply. Try again.'); }
  if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error('Invalid reply. Try again.');
  if (!response.ok) {
    const error = new Error(typeof body.error === 'string' ? body.error : 'Receiving is unavailable.');
    error.status = response.status;
    throw error;
  }
  return body;
}

function savedRequest(storage, key) {
  try {
    const raw = storage.getItem(key);
    if (REQUEST_ID.test(raw)) return { request_id: raw }; // Older versions stored the request ID alone.
    const saved = JSON.parse(raw || 'null');
    if (REQUEST_ID.test(saved?.request_id) && validId(saved.inventory_id)) return saved;
  } catch { /* The user can still browse arrivals when storage is unavailable. */ }
  return null;
}

export function bootReceiving({ document, send, crypto, storage, location = globalThis.location }) {
  const $ = id => document.getElementById(id);
  const list = $('receiving-list'), search = $('receiving-search'), more = $('receiving-more');
  const listRetry = $('receiving-list-retry'), listStatus = $('receiving-list-status');
  const receipt = { key: RECEIPT_KEY, path: '/api/receiving', pending: savedRequest(storage, RECEIPT_KEY) };
  const retry = { key: RETRY_KEY, path: '/api/receiving/sheet-retry', pending: savedRequest(storage, RETRY_KEY) };
  const params = new URLSearchParams(location?.search || '');
  const retryQuery = params.get('retry');
  const deepRetry = params.getAll('retry').length === 1 && validId(retryQuery) ? retryQuery : null;
  let scope, csrf, busy = false, retryUnit = null, returnFocus;
  let version = 0, cursor = null, loading = false, debounce, listController;
  const pairs = new Map();

  function say(message) {
    const status = $('receiving-status');
    status.hidden = !message;
    status.textContent = message;
  }

  function listMessage(message) {
    listStatus.textContent = message;
    listStatus.hidden = !message;
  }

  const api = async (path, body, signal) => reply(await send(path, {
    method: body ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store', signal,
    headers: { 'X-Scan-Request': '1', ...(body ? { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf } : {}) },
    ...(body ? { body: JSON.stringify({ scope, ...body }) } : {}),
  }));

  function updateControls() {
    $('receiving-controls').hidden = !scope || Boolean(receipt.review || retryUnit);
    $('receiving-review-panel').hidden = !receipt.review;
    $('receiving-confirm').disabled = busy || Boolean(receipt.pending && !receipt.absent);
    $('receiving-cancel').disabled = busy;
    $('receiving-check-request').hidden = !receipt.pending || Boolean(retryUnit);
    $('receiving-check-request').disabled = busy;
    $('receiving-sheet-panel').hidden = !retryUnit;
    $('receiving-sheet-close').disabled = busy || Boolean(retry.pending && !retry.absent);
    $('receiving-sheet-details').hidden = !retry.review;
    $('receiving-sheet-review').hidden = Boolean(retry.review || (retry.pending && !retry.absent));
    $('receiving-sheet-review').disabled = busy;
    $('receiving-sheet-confirm').hidden = !retry.review || Boolean(retry.pending && !retry.absent);
    $('receiving-sheet-confirm').disabled = busy;
    $('receiving-sheet-check-request').hidden = !retry.pending || retry.absent;
    $('receiving-sheet-check-request').disabled = busy;
  }

  async function run(action) {
    if (busy) return;
    busy = true; updateControls();
    try { await action(); }
    catch (error) { say(error.message); }
    finally { busy = false; updateControls(); }
  }

  const name = unit => unit.product_name || 'Unnamed pair';
  const size = unit => unit.size ? `Size ${unit.size}` : 'Size unavailable';
  const facts = unit => [size(unit), unit.style_code, unit.location, unit.purchase_date, unit.inventory_id]
    .filter(Boolean).join(' · ');

  function renderPair(unit) {
    const held = unit.identity_hold || (unit.sheet_sync_status && unit.sheet_sync_status !== 'synced');
    const row = document.createElement(held ? 'a' : 'button'), detail = document.createElement('small');
    row.className = 'secondary product-match';
    row.textContent = name(unit);
    detail.textContent = held ? `${facts(unit)} · ${unit.identity_hold ? 'Check identity' : 'Check Sheet sync'}` : facts(unit);
    row.append(detail);
    if (held) row.href = `/stock/${encodeURIComponent(unit.inventory_id)}`;
    else {
      row.type = 'button';
      row.addEventListener('click', () => {
        returnFocus = row;
        return run(() => reviewPair(unit.inventory_id));
      });
    }
    list.append(row);
  }

  function invalidateList() {
    version++;
    clearTimeout(debounce);
    listController?.abort();
    loading = false; cursor = null;
    pairs.clear(); list.replaceChildren();
    more.hidden = listRetry.hidden = true;
  }

  async function loadPairs(append = false) {
    if (append && (!cursor || loading)) return;
    if (!append) invalidateList();
    const current = version, query = search.value.trim();
    const args = new URLSearchParams({ view: 'all', status: 'Pending', limit: '24', query, ...(append ? { after: cursor } : {}) });
    loading = true; more.disabled = true;
    listMessage('Loading pairs…');
    const controller = listController = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15_000);
    try {
      const data = await api('/api/stock?' + args, null, controller.signal);
      if (current !== version) return;
      if (!Array.isArray(data.units) || (data.next_after !== null && !validId(data.next_after))) {
        throw new Error('Couldn’t read pending pairs.');
      }
      for (const unit of data.units) {
        if (!validId(unit?.inventory_id) || unit.status !== 'Pending' || pairs.has(unit.inventory_id)) continue;
        pairs.set(unit.inventory_id, unit); renderPair(unit);
      }
      cursor = data.next_after;
      more.hidden = !cursor; listRetry.hidden = true;
      listMessage(pairs.size ? '' : query ? 'No pending pairs match.' : 'No pending arrivals.');
    } catch (error) {
      if (current !== version) return;
      listMessage(error.name === 'AbortError' ? 'Loading pairs timed out.' : error.message);
      listRetry.hidden = append;
    } finally {
      clearTimeout(timeout);
      if (current === version) { loading = false; more.disabled = false; }
    }
  }

  function showRetry(inventory_id, unit) {
    retryUnit = { ...unit, inventory_id };
    retry.review = null;
    $('receiving-sheet-title').textContent = 'Sheet update pending';
    $('receiving-sheet-pair').textContent = [unit?.product_name, unit?.size && size(unit), inventory_id].filter(Boolean).join(' · ');
  }

  async function reviewPair(inventory_id) {
    if (receipt.pending && (!receipt.absent || (receipt.pending.inventory_id && receipt.pending.inventory_id !== inventory_id))) {
      say('Check the previous arrival first.'); return;
    }
    say('');
    const result = await api(receipt.path + '/review', { inventory_id });
    if (result.inventory_id !== inventory_id || result.unit?.inventory_id !== inventory_id || result.unit.status !== 'Pending' ||
        typeof result.review_token !== 'string' || !result.review_token) throw new Error('Review didn’t match the selected pair.');
    receipt.review = result;
    const unit = result.unit, detail = $('receiving-details'), summary = document.createElement('div');
    const title = document.createElement('strong'), description = document.createElement('p');
    title.textContent = name(unit); description.textContent = facts(unit); description.className = 'small-note';
    summary.append(title, description); detail.replaceChildren(summary);
    updateControls(); $('receiving-review-title').focus?.();
  }

  async function reviewRetry() {
    if (!validId(retryUnit?.inventory_id)) return;
    if (retry.pending && (!retry.absent || (retry.pending.inventory_id && retry.pending.inventory_id !== retryUnit.inventory_id))) {
      say('Check the previous Sheet update first.'); return;
    }
    say('');
    const inventory_id = retryUnit.inventory_id;
    const result = await api(retry.path + '/review', { inventory_id });
    if (result.inventory_id !== inventory_id || result.unit?.inventory_id !== inventory_id ||
        typeof result.review_token !== 'string' || !result.review_token) throw new Error('Review didn’t match the selected pair.');
    showRetry(inventory_id, result.unit);
    retry.review = result;
    $('receiving-sheet-title').textContent = 'Review Sheet update';
    updateControls(); $('receiving-sheet-title').focus?.();
  }

  function finish(workflow, saved) {
    const { inventory_id, request_id, mirror_state } = saved;
    if (!validId(inventory_id) || request_id !== workflow.pending?.request_id ||
        (workflow.pending.inventory_id && inventory_id !== workflow.pending.inventory_id) ||
        !['synced', 'needs_review'].includes(mirror_state) ||
        (workflow === receipt && saved.status !== 'Inventory')) {
      throw new Error('Couldn’t verify the saved request.');
    }
    const unit = workflow.review?.unit || pairs.get(inventory_id) ||
      (retryUnit?.inventory_id === inventory_id ? retryUnit : null);
    workflow.review = null;
    if (workflow === retry && saved.completed === false) {
      showRetry(inventory_id, unit);
      say('The Sheet update is still unverified.');
      return;
    }
    storage.removeItem(workflow.key); workflow.pending = null; workflow.absent = false;
    if (mirror_state === 'needs_review') {
      showRetry(inventory_id, unit);
      say(workflow === receipt ? 'Pair received. Sheet update pending.' : 'Sheet update still needs review.');
    } else {
      retryUnit = null;
      say(workflow === receipt ? 'Pair received and synced.' : 'Sheet update synced.');
    }
    if (workflow === receipt && scope) return loadPairs();
  }

  async function check(workflow, reason = '') {
    if (!workflow.pending) return;
    workflow.absent = false;
    try {
      const saved = await api(workflow.path + '/requests/' + encodeURIComponent(workflow.pending.request_id));
      await finish(workflow, saved);
      return true;
    } catch (error) {
      if (error.status === 404) {
        workflow.absent = true;
        if (workflow === retry && !validId(retryUnit?.inventory_id)) retryUnit = null;
        say(reason || (workflow === receipt
          ? 'No saved arrival yet. Review the same pair to try again.'
          : 'No saved Sheet update yet. Review it to try again.'));
      } else say(workflow === receipt ? 'Arrival status is unavailable. Check again.' : 'Sheet update status is unavailable. Check again.');
    }
  }

  async function confirm(workflow) {
    if (!workflow.review || (workflow.pending && !workflow.absent)) return;
    const { inventory_id, review_token } = workflow.review;
    let request_id = workflow.pending?.request_id;
    if (!request_id) request_id = crypto?.randomUUID?.().replaceAll('-', '');
    if (!REQUEST_ID.test(request_id)) throw new Error('Reload over HTTPS.');
    const request = { request_id, inventory_id };
    try { storage.setItem(workflow.key, JSON.stringify(request)); }
    catch { throw new Error('Enable browser storage to save this request.'); }
    workflow.pending = request; workflow.absent = false;
    try {
      const saved = await api(workflow.path + '/confirm', {
        ...request, review_token, ...(workflow === receipt ? { physical_possession: true } : {}),
      });
      await finish(workflow, saved);
    } catch (error) {
      try { await check(workflow, error.status === 409 ? error.message : ''); }
      finally { workflow.review = null; }
    }
  }

  search.addEventListener('input', () => {
    invalidateList();
    listMessage('Loading pairs…');
    debounce = setTimeout(() => void loadPairs(), 200);
  });
  more.addEventListener('click', () => loadPairs(true));
  listRetry.addEventListener('click', () => loadPairs());
  $('receiving-check-request').addEventListener('click', () => run(() => check(receipt)));
  $('receiving-confirm').addEventListener('click', () => run(() => confirm(receipt)));
  $('receiving-cancel').addEventListener('click', () => {
    if (busy) return;
    receipt.review = null; updateControls(); returnFocus?.focus?.();
  });
  $('receiving-sheet-review').addEventListener('click', () => run(reviewRetry));
  $('receiving-sheet-confirm').addEventListener('click', () => run(() => confirm(retry)));
  $('receiving-sheet-check-request').addEventListener('click', () => run(() => check(retry)));
  $('receiving-sheet-close').addEventListener('click', () => {
    if (busy || (retry.pending && !retry.absent)) return;
    retryUnit = null; retry.review = null; updateControls(); search.focus?.();
  });

  const init = async () => {
    const config = await api(receipt.path + '/config');
    if (config.enabled !== true || !['isolated_test', 'business_rehearsal', 'business'].includes(config.scope) || typeof config.csrf_token !== 'string') {
      say('Receiving is unavailable.'); return;
    }
    scope = config.scope; csrf = config.csrf_token;
    say('');
    await check(receipt);
    const retryId = retry.pending?.inventory_id || deepRetry;
    let retryChecked = false;
    if (retry.pending) {
      showRetry(retryId, retryUnit?.inventory_id === retryId ? retryUnit : null);
      retryChecked = await check(retry);
    }
    if (deepRetry && !retryChecked && (!retry.pending || retry.absent) && retryId === deepRetry) {
      showRetry(deepRetry, retryUnit?.inventory_id === deepRetry ? retryUnit : null);
      await reviewRetry();
    }
  };
  const ready = run(init).then(() => { if (scope && !pairs.size && !loading) return loadPairs(); });
  return { ready };
}

if (typeof document !== 'undefined' && document.getElementById('receiving-status')) {
  bootReceiving({ document, send: fetch, crypto: globalThis.crypto, storage: sessionStorage });
}
