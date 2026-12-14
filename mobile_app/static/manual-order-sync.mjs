const KEY = "inventoryiq-isolated-order-sync-request";
const REQUEST = /^[0-9a-f]{32}$/;
const STATUSES = ["running", "succeeded", "failed", "skipped", "needs_review"];
const SCOPES = ["isolated_test", "business"];

async function reply(response) {
  if (response.status === 401) throw new Error("Sign-in expired. Reload InventoryIQ and sign in again.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Test order sync is unavailable. Check Activity before trying again.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Test order sync reply was unreadable. Check Activity before trying again."); }
  if (!response.ok) throw new Error("Test order sync is unavailable. Check Activity before trying again.");
  return body;
}

export function bootManualOrderSync({ document, fetch: send, storage, randomUUID }) {
  const $ = selector => document.querySelector(selector);
  const panel = $("#manual-order-sync-controls"), reviewButton = $("#manual-orders-review");
  const confirmButton = $("#manual-orders-confirm"), checkButton = $("#manual-orders-check");
  const summary = $("#manual-orders-review-summary"), status = $("#manual-orders-status");
  let csrf = null, scope = null, reviewed = false, pending = null, busy = false;

  function show(message, error = false) {
    status.textContent = message;
    status.classList.toggle("error", error);
  }
  function saved() {
    try {
      const value = storage.getItem(KEY);
      return REQUEST.test(value || "") ? value : null;
    } catch { return null; }
  }
  function remember(value) {
    try { storage.setItem(KEY, value); return true; }
    catch { return false; }
  }
  async function configure() {
    panel.hidden = true;
    try {
      const body = await reply(await send("/api/operations/manual/config", {
        method: "GET", credentials: "same-origin", cache: "no-store",
        headers: { "X-Scan-Request": "1" },
      }));
      if (body?.enabled === false) return;
      if (body?.enabled !== true || !SCOPES.includes(body.scope) ||
          !Array.isArray(body.actions) || !body.actions.includes("stockx_orders") ||
          typeof body.csrf_token !== "string" || !/^[A-Za-z0-9_-]{40,100}$/.test(body.csrf_token)) {
        throw new Error("Test order sync configuration was invalid.");
      }
      csrf = body.csrf_token; scope = body.scope;
      if (scope === "business") {
        const title = $("#manual-orders-title");
        if (title) title.textContent = "StockX order sync";
      }
      panel.hidden = false;
      pending = saved();
      if (pending) {
        checkButton.hidden = false;
        show(`Saved request ${pending}. Check its outcome before another test sync.`);
      } else show("Review the isolated test sync before running it.");
    } catch (error) { show(error.message, true); }
  }
  function review() {
    if (!csrf || busy) return;
    if (pending) { show("Check the saved request before running another test sync.", true); return; }
    reviewed = true;
    summary.hidden = false;
    summary.textContent = scope === "business"
      ? "This runs the StockX order sync once now (same as !sync). It records payout-ready sales in inventory and the Sheet. Results are saved in Activity."
      : "This requests one fake StockX order sync using only the injected test database and fake/copied Sheet. Results will be saved in Activity.";
    confirmButton.hidden = false;
    show("Confirm to run this isolated test job once.");
  }
  async function confirm() {
    if (!csrf || !reviewed || pending || busy) return;
    const requestId = randomUUID().replaceAll("-", "");
    if (!REQUEST.test(requestId)) { show("Could not create a safe request ID.", true); return; }
    if (!remember(requestId)) {
      show("Browser storage is unavailable. Enable it so a lost reply can be recovered.", true); return;
    }
    pending = requestId; busy = true; confirmButton.disabled = true; checkButton.hidden = false;
    show(`Request ${requestId} saved. Check Activity before another test sync.`);
    try {
      const body = await reply(await send("/api/operations/manual/stockx_orders", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": csrf },
        body: JSON.stringify({ scope, request_id: requestId }),
      }));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) {
        throw new Error("Test order sync reply was invalid. Check saved status.");
      }
      show(`Test order sync ${body.status.replaceAll("_", " ")}. Check Activity for the saved result.`);
      reviewed = false; confirmButton.hidden = true;
    } catch (error) { show(`${error.message} Check the saved request before trying again.`, true); }
    finally { busy = false; confirmButton.disabled = false; }
  }
  async function check() {
    const requestId = pending || saved();
    if (!requestId || busy) return;
    busy = true; checkButton.disabled = true;
    try {
      const body = await reply(await send(`/api/operations/manual/${requestId}`, {
        method: "GET", credentials: "same-origin", cache: "no-store",
        headers: { "X-Scan-Request": "1" },
      }));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) {
        throw new Error("Saved test order sync status was invalid. Check Activity.");
      }
      show(`Test order sync ${body.status.replaceAll("_", " ")}. See Activity for the saved result.`);
      if (body.status !== "running") {
        pending = null;
        try { storage.removeItem(KEY); } catch { /* Keep saved status for next load. */ }
      }
    } catch (error) { show(error.message, true); }
    finally { busy = false; checkButton.disabled = false; }
  }

  reviewButton.addEventListener("click", review);
  confirmButton.addEventListener("click", () => { void confirm(); });
  checkButton.addEventListener("click", () => { void check(); });
  void configure();
  return { configure, review, confirm, check };
}

if (typeof document !== "undefined" && document.querySelector("#manual-order-sync-controls")) {
  bootManualOrderSync({ document, fetch, storage: window.localStorage, randomUUID: () => crypto.randomUUID() });
}
