// "Run FEED scan" control for Research. The server decides whether it exists;
// all text is set with textContent and the saved results are never cleared here.
const ACTIVE = new Set(["pending", "started"]);
const STATES = new Set(["pending", "started", "completed", "failed", "not_started", "needs_review"]);
const count = value => Number.isInteger(value) && value >= 0 && value <= 100000;

export function checkScan(scan) {
  if (scan === null) return null;
  if (!scan || typeof scan !== "object" || !/^[0-9a-f]{32}$/.test(scan.request_id) || !STATES.has(scan.status)) throw new Error("FEED scan status was invalid.");
  const progress = scan.progress;
  if (progress != null && (!count(progress.products) || !count(progress.pages)
    || (progress.total != null && (!count(progress.total) || progress.total < progress.products)))) throw new Error("FEED scan status was invalid.");
  const summary = scan.summary;
  if (summary != null && !["products", "new", "price_changes"].every(key => count(summary[key]))) throw new Error("FEED scan status was invalid.");
  if (scan.status === "completed" && summary == null) throw new Error("FEED scan status was invalid.");
  return scan;
}

export function describeScan(scan) {
  if (!scan) return {text: "", busy: false, retry: false};
  if (scan.status === "pending") return {text: "Starting…", busy: true, retry: false};
  if (scan.status === "started") {
    // Progress is informational only; it never becomes a result. A total is shown only when the PC reported one.
    const p = scan.progress;
    const text = !p ? "Scanning…" : p.total != null && p.total > 0 ? `Scanning… ${p.products} of ${p.total}` : `Scanning… ${p.products} found`;
    return {text, busy: true, retry: false};
  }
  if (scan.status === "completed") {
    const s = scan.summary;
    return {text: `Done: ${s.products} products · ${s.new} new · ${s.price_changes} price changes`, busy: false, retry: false};
  }
  if (scan.status === "not_started") {
    const text = scan.reason === "queue_failed" ? "Couldn't start. Retry." : "PC is offline.";
    return {text, busy: false, retry: true};
  }
  if (scan.status === "failed") return {text: "Failed. Last results kept.", busy: false, retry: true};
  return {text: "Needs review — see Activity.", busy: false, retry: true};
}

export function describeLast(last) {
  if (!last) return "";
  return `Last scan: ${last.products} products · ${last.new} new · ${last.price_changes} price changes`;
}

async function read(response) {
  if (response.redirected || !(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Unexpected reply. Sign in again if needed.");
  return {ok: response.ok, status: response.status, data: await response.json()};
}

export function bootFeedTrigger({document, send = fetch, delay = setTimeout, newId = () => crypto.randomUUID().replaceAll("-", ""), onCompleted = () => {}}) {
  const box = document.querySelector("#feed-scan-box"), run = document.querySelector("#feed-scan-run");
  const retry = document.querySelector("#feed-scan-retry"), status = document.querySelector("#feed-scan-status");
  const last = document.querySelector("#feed-scan-last");
  if (!box || !run || !retry || !status) return;
  box.hidden = true;
  let epoch = 0, current = null;

  function show(scan, lastCompleted) {
    const view = describeScan(scan);
    status.textContent = view.text;
    run.disabled = view.busy; retry.hidden = !view.retry;
    run.hidden = view.retry;
    if (last) last.textContent = describeLast(lastCompleted === undefined ? current : lastCompleted);
  }

  async function poll(id, attempt = 0) {
    if (id !== epoch) return;
    try {
      const {ok, data} = await read(await send("/api/feed/scan", {credentials: "same-origin", cache: "no-store"}));
      if (id !== epoch) return;
      if (!ok || data.enabled !== true) throw new Error(typeof data.error === "string" ? data.error : "Couldn't read scan status.");
      const scan = checkScan(data.scan);
      current = data.last_completed || current;  // progress polls never blank the last completed result
      show(scan, current);
      if (scan && ACTIVE.has(scan.status)) {
        if (attempt < 1200) delay(() => { void poll(id, attempt + 1); }, 3000);
        else status.textContent = "Still running. Check Activity.";
      } else if (scan && scan.status === "completed") onCompleted();
    } catch (error) { if (id === epoch) status.textContent = error.message; }
  }

  async function start() {
    const id = ++epoch;
    let requestId;
    try { requestId = newId(); } catch { requestId = ""; }
    if (!/^[0-9a-f]{32}$/.test(requestId)) { status.textContent = "Reload the app over HTTPS."; return; }
    run.disabled = true; retry.hidden = true; run.hidden = false;
    status.textContent = describeScan({status: "pending"}).text;
    try {
      const {ok, status: code, data} = await read(await send("/api/feed/scan", {method: "POST", credentials: "same-origin", cache: "no-store",
        headers: {"Content-Type": "application/json", "X-Scan-Request": "1"}, body: JSON.stringify({request_id: requestId})}));
      if (id !== epoch) return;
      const scan = checkScan(ok ? data : code === 409 ? data.scan : null);
      if (!scan) throw new Error(typeof data.error === "string" ? data.error : "Couldn't start the scan.");
      show(scan);
      if (ACTIVE.has(scan.status)) delay(() => { void poll(id); }, 3000);
    } catch (error) { if (id === epoch) { status.textContent = error.message; run.disabled = false; } }
  }

  run.addEventListener("click", start);
  retry.addEventListener("click", start);
  void send("/api/feed/scan", {credentials: "same-origin", cache: "no-store"})
    .then(response => response.status === 404 ? {status: 404} : read(response)).then(({ok, status: code, data}) => {
    if (code === 404) {
      box.hidden = false;
      run.disabled = true;
      status.textContent = "Connect the Windows FEED worker to start scans here.";
      return;
    }
    if (!ok || data.enabled !== true) return;
    const scan = checkScan(data.scan);
    current = data.last_completed || null;
    box.hidden = false;
    show(scan, current);
    if (scan && ACTIVE.has(scan.status)) void poll(++epoch);
    else if (current) onCompleted();
  }).catch(() => { box.hidden = true; }).finally(() => {
    if (!box.hidden && globalThis.location?.hash === "#feed-scan-box") box.scrollIntoView?.({block:"start"});
  });
}
