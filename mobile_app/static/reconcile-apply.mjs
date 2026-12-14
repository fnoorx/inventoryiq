const ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const UUID = /^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$/;
const fields = new Set(["status", "style_code", "product_name", "size", "location", "item_type",
  "purchase_date", "sale_date", "platform", "payout", "price_paid", "total_cost", "floor_override",
  "identity_hold", "repricer_blocked", "repricer_block_reason"]);
const displayValue = v => v === null ? "Missing / empty" : String(v);
const validValue = value => value === null || typeof value === "boolean" ||
  typeof value === "string" && value.length <= 200 && !/[\x00-\x1f\x7f]/.test(value) && value !== "Unavailable";

export function bootReconcileApply({ document, fetch: send, crypto, storage }) {
  const $ = selector => document.querySelector(selector);
  const review = $("#apply-review"), confirm = $("#apply-confirm"), recover = $("#apply-recover");
  const status = $("#apply-status"), requestField = $("#apply-request"), list = $("#apply-changes");
  let token = null, csrf = null, scope = null, busy = false;
  try { requestField.value = storage?.getItem("inventoryiq-test-reconcile-request") || ""; } catch { /* optional recovery */ }
  const headers = () => ({ "X-Scan-Request": "1" });
  const post = (path, body) => send(path, { method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { ...headers(), "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: JSON.stringify(body) });
  async function json(response) {
    if (!response.ok || response.redirected || !response.headers.get("content-type")?.includes("application/json")) throw Error("unavailable");
    return response.json();
  }
  function lock(value) { busy = value; review.disabled = value; recover.disabled = value; confirm.disabled = value || !token; }
  async function reviewCurrent() {
    if (busy) return;
    token = null; list.replaceChildren(); lock(true);
    status.textContent = "Reviewing…";
    try {
      const config = await json(await send("/api/operations/reconcile-apply/config", {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: headers() }));
      if (config.enabled !== true || !["isolated_test", "business"].includes(config.scope) ||
          typeof config.csrf_token !== "string") throw Error("disabled");
      csrf = config.csrf_token; scope = config.scope;
      const data = await json(await post("/api/operations/reconcile-apply/review", { scope }));
      if (data.scope !== scope || typeof data.eligible !== "boolean" || !Array.isArray(data.changes) ||
          !data.issue_counts || Object.values(data.issue_counts).some(n => !Number.isSafeInteger(n) || n < 0)) throw Error("invalid");
      if (!data.eligible) { status.textContent = "Can't apply: fix the issues (or get under 200 changes) and review again."; return; }
      if (!data.changes.length || data.changes.length > 200 || typeof data.review_token !== "string" ||
          data.changes.some(c => !c || typeof c.inventory_id !== "string" || !ID.test(c.inventory_id) || /^INV-0+$/.test(c.inventory_id) ||
            !fields.has(c.field) || !validValue(c.old_value) || !validValue(c.new_value)) ||
          // Business reconcile (same as !reconcile apply) applies only per-ID changes;
          // rows with issues are skipped by the service and reported here.
          (scope !== "business" && Object.values(data.issue_counts).some(n => n !== 0))) throw Error("invalid");
      for (const change of data.changes) {
        const item = document.createElement("li"), title = document.createElement("strong"), detail = document.createElement("p");
        title.textContent = `${change.inventory_id} · ${change.field.replaceAll("_", " ")}`;
        detail.textContent = `Before: ${displayValue(change.old_value)} → After: ${displayValue(change.new_value)}`;
        item.append(title, detail); list.append(item);
      }
      token = data.review_token;
      const issues = Object.values(data.issue_counts).reduce((sum, n) => sum + n, 0);
      status.textContent = scope === "business"
        ? `Review all ${data.changes.length} field changes below. ${issues ? `${issues} rows need review and will be skipped. ` : ""}Confirm to apply them to inventory.`
        : `Review all ${data.changes.length} test field changes below. Confirm to apply them to test inventory.`;
    } catch { status.textContent = "Unavailable."; }
    finally { lock(false); }
  }
  async function confirmReview() {
    if (busy || !token) return;
    const reviewed = token; token = null; lock(true);
    let requestId;
    try {
      requestId = crypto.randomUUID().replaceAll("-", "");
      if (!UUID.test(requestId)) throw Error("uuid");
      requestField.value = requestId;
      try { storage?.setItem("inventoryiq-test-reconcile-request", requestId); } catch { /* visible field remains */ }
      status.textContent = "Applying…";
      const result = await json(await post("/api/operations/reconcile-apply/confirm", {
        scope, request_id: requestId, review_token: reviewed }));
      if (result.request_id !== requestId || result.status !== "succeeded" || result.second_preview_noop !== true) throw Error("uncertain");
      status.textContent = "Applied. Nothing left to change.";
    } catch { status.textContent = requestId ? "Result unclear. Check this request ID first." : "Couldn't start. Nothing sent."; }
    finally { lock(false); }
  }
  async function recoverStatus() {
    if (busy) return;
    token = null; lock(true);
    const id = String(requestField.value || "").trim();
    try {
      if (!UUID.test(id)) throw Error("invalid");
      const result = await json(await send(`/api/operations/reconcile-apply/${id}`, { method: "GET",
        credentials: "same-origin", cache: "no-store", headers: headers() }));
      if (result.request_id !== id || result.status !== "succeeded") throw Error("invalid");
      status.textContent = "Applied. Nothing left to change.";
    } catch { status.textContent = "Not found. Check the ID and Activity."; }
    finally { lock(false); }
  }
  review.addEventListener("click", () => { void reviewCurrent(); });
  confirm.addEventListener("click", () => { void confirmReview(); });
  recover.addEventListener("click", () => { void recoverStatus(); });
  return { reviewCurrent, confirmReview, recoverStatus };
}

if (typeof document !== "undefined" && document.querySelector("#apply-review")) {
  let storage; try { storage = window.localStorage; } catch { storage = null; }
  bootReconcileApply({ document, fetch, crypto: window.crypto, storage });
}
