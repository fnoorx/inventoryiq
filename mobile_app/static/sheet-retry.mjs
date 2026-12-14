const KEY = "inventoryiq-isolated-sheet-retry-request";
const ID = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const REQUEST = /^[0-9a-f]{32}$/;
const SCOPES = ["isolated_test", "business"];

async function jsonReply(response) {
  if (response.status === 401) throw new Error("Sign-in expired. Reload InventoryIQ and sign in again.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Test Sheet retry is unavailable. Check Activity before trying again.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Test Sheet retry reply was unreadable. Check Activity before trying again."); }
  if (!response.ok) throw new Error(typeof body?.error === "string" && body.error.length <= 160 ? body.error :
    "Test Sheet retry is unavailable. Check Activity before trying again.");
  return body;
}

export function bootSheetRetry({ document, fetch: send, storage, randomUUID }) {
  const $ = selector => document.querySelector(selector);
  const panel = $("#sheet-retry-test-controls"), input = $("#sheet-retry-id");
  const reviewButton = $("#sheet-retry-review"), confirmButton = $("#sheet-retry-confirm");
  const checkButton = $("#sheet-retry-check"), summary = $("#sheet-retry-review-summary");
  const status = $("#sheet-retry-status");
  let csrf = null, scope = null, reviewed = null, pending = null, busy = false;

  function show(message, error = false) {
    status.textContent = message;
    status.classList.toggle("error", error);
  }
  function saved() {
    try {
      const value = JSON.parse(storage.getItem(KEY) || "null");
      if (value && REQUEST.test(value.request_id) && ID.test(value.inventory_id) && !/^INV-0+$/.test(value.inventory_id)) return value;
    } catch { /* Browser storage can be disabled. */ }
    return null;
  }
  function remember(value) {
    try { storage.setItem(KEY, JSON.stringify(value)); return true; }
    catch { return false; }
  }
  async function check() {
    const value = pending || saved();
    if (!value || busy) return;
    busy = true; checkButton.disabled = true;
    try {
      const body = await jsonReply(await send(`/api/operations/sheet-retry/${value.request_id}`, {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      }));
      if (body?.request_id !== value.request_id || !["running", "succeeded", "needs_review"].includes(body.status)) {
        throw new Error("Saved test retry status was invalid. Check Activity.");
      }
      show(`Test Sheet retry for ${value.inventory_id}: ${body.status.replaceAll("_", " ")}. See Activity for the saved record.`);
      if (body.status !== "running") {
        pending = null; confirmButton.hidden = true;
      }
    } catch (error) { show(error.message, true); }
    finally { busy = false; checkButton.disabled = false; }
  }
  async function configure() {
    panel.hidden = true;
    try {
      const body = await jsonReply(await send("/api/operations/sheet-retry/config", {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      }));
      if (body?.enabled === false) return;
      if (body?.enabled !== true || !SCOPES.includes(body.scope) ||
          typeof body.csrf_token !== "string" || !/^[A-Za-z0-9_-]{40,100}$/.test(body.csrf_token)) {
        throw new Error("Test Sheet retry configuration was invalid.");
      }
      csrf = body.csrf_token; scope = body.scope; panel.hidden = false;
      pending = saved();
      if (pending) {
        checkButton.hidden = false;
        show(`Saved request ${pending.request_id} for ${pending.inventory_id}. Check its outcome before another retry.`);
      } else show("Enter a test inventory ID to review its saved pending state.");
    } catch (error) { show(error.message, true); }
  }
  async function review() {
    if (!csrf || busy) return;
    if (pending) { show("Check the saved request before reviewing another test retry.", true); return; }
    const inventoryId = input.value.trim();
    if (!ID.test(inventoryId) || /^INV-0+$/.test(inventoryId)) {
      show("Enter an exact permanent inventory ID.", true); return;
    }
    busy = true; reviewButton.disabled = true; confirmButton.hidden = true; reviewed = null;
    try {
      const body = await jsonReply(await send("/api/operations/sheet-retry/review", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": csrf },
        body: JSON.stringify({ scope, inventory_id: inventoryId }),
      }));
      if (body?.scope !== scope || body.inventory_id !== inventoryId ||
          !["pending", "retry_pending"].includes(body.sheet_sync_status) ||
          !(body.sheet_pending_fields === null || typeof body.sheet_pending_fields === "string") ||
          typeof body.review_token !== "string" || body.review_token.length > 1024 ||
          body.expires_in_seconds !== 600) throw new Error("Test Sheet retry review was invalid.");
      reviewed = { inventory_id: inventoryId, token: body.review_token };
      summary.hidden = false;
      summary.textContent = `${inventoryId} is ${body.sheet_sync_status.replaceAll("_", " ")}. ${body.sheet_pending_fields ? `Pending fields: ${body.sheet_pending_fields}. ` : ""}This is a saved database state, not a fresh Sheet check.`;
      if (Array.isArray(body.copied_sheet_changes) && body.copied_sheet_changes.length <= 30) {
        summary.textContent = `${inventoryId}: reviewed against the complete copied Sales tab. Planned copied-tab changes: ` +
          (body.copied_sheet_changes.map(change => `${change.field}: ${change.old_value ?? "blank"} → ${change.new_value ?? "blank"}`).join("; ") ||
           "No cell changes; confirm the existing matching row and record sync success.");
      }
      confirmButton.hidden = false;
      show("Review the test unit, then confirm its fake/copied Sheet retry.");
    } catch (error) { show(error.message, true); }
    finally { busy = false; reviewButton.disabled = false; }
  }
  async function confirm() {
    if (!reviewed || !csrf || busy || pending) return;
    const requestId = randomUUID().replaceAll("-", "");
    if (!REQUEST.test(requestId)) { show("Could not create a safe request ID.", true); return; }
    const value = { request_id: requestId, inventory_id: reviewed.inventory_id };
    if (!remember(value)) {
      show("Browser storage is unavailable. Enable it so a lost reply can be recovered.", true); return;
    }
    pending = value; busy = true; confirmButton.disabled = true; checkButton.hidden = false;
    show(`Request ${requestId} saved. Check Activity before any further retry.`);
    try {
      const body = await jsonReply(await send("/api/operations/sheet-retry/confirm", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": csrf },
        body: JSON.stringify({ scope, inventory_id: value.inventory_id,
          request_id: requestId, review_token: reviewed.token }),
      }));
      if (body?.request_id !== requestId || !["running", "succeeded", "needs_review"].includes(body.status)) {
        throw new Error("Test retry reply was invalid. Check saved status.");
      }
      show(`Test retry ${body.status.replaceAll("_", " ")}. Check saved outcome in Activity.`);
      reviewed = null; confirmButton.hidden = true;
    } catch (error) { show(`${error.message} Check the saved request before trying again.`, true); }
    finally { busy = false; confirmButton.disabled = false; }
  }

  reviewButton.addEventListener("click", () => { void review(); });
  confirmButton.addEventListener("click", () => { void confirm(); });
  checkButton.addEventListener("click", () => { void check(); });
  input.addEventListener("input", () => { reviewed = null; confirmButton.hidden = true; summary.hidden = true; });
  void configure();
  return { configure, review, confirm, check };
}

if (typeof document !== "undefined" && document.querySelector("#sheet-retry-test-controls")) {
  bootSheetRetry({ document, fetch, storage: window.localStorage, randomUUID: () => crypto.randomUUID() });
}
