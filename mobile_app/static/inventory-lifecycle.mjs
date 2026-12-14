const UUID = /^[a-f0-9]{32}$/;
const ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const SHORT = value => typeof value === "string" ? value.replace(/[\r\n\u0000-\u001f]/g, " ").slice(0, 180) : "";

export function bootInventoryLifecycle({ document, fetch: send, location = globalThis.location,
  storage = globalThis.sessionStorage, uuid = () => globalThis.crypto.randomUUID().replaceAll("-", "") }) {
  const $ = selector => document.querySelector(selector), panel = $("#inventory-lifecycle");
  if (!panel) return {};
  const id = (location?.pathname || "").split("/")[2];
  const storageKey = `inventoryiq-lifecycle-v1:${id}`;
  const status = $("#lifecycle-status"), action = $("#lifecycle-action");
  const dialog = $("#lifecycle-review");
  let removeFromOverview = new URLSearchParams(location?.search).get("remove") === "1";
  let scope = null, csrf = "", unit = null, proof = null, reviewed = null, pending = null, busy = false, generation = 0, reviewGeneration = 0, absent = false;
  const say = (message, error = false) => { status.textContent = message; status.classList.toggle("error", error); };
  const hideReview = () => { reviewGeneration++; reviewed = null; dialog.close?.(); dialog.hidden = true; };
  async function call(path, body = null, allow404 = false) {
    const headers = { "X-Scan-Request": "1" };
    if (body) Object.assign(headers, { "Content-Type": "application/json", "X-CSRF-Token": csrf });
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 20_000);
    let response;
    try { response = await send(`/api/inventory-lifecycle/${path}`, { method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
      headers, body: body ? JSON.stringify(body) : undefined, signal: controller.signal }); }
    catch (error) { if (error.name === "AbortError") throw new Error("Request timed out. Check the saved request before retrying."); throw error; }
    finally { clearTimeout(timeout); }
    if (allow404 && response.status === 404) return null;
    if (response.status === 401) throw new Error("Sign-in expired. Reload InventoryIQ.");
    if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) throw new Error("Lifecycle reply unavailable. Check the saved request.");
    let value;
    try { value = JSON.parse(await response.text()); } catch { throw new Error("Lifecycle reply unreadable. Check the saved request."); }
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid lifecycle reply. Check Activity.");
    if (!response.ok) {
      const reason = [400, 409].includes(response.status) ? SHORT(value.error) : "";
      const error = new Error(reason || "Lifecycle request failed. Check the saved unit and Activity."); error.status = response.status; throw error;
    }
    return value;
  }
  function updateControls() {
    const deleted = unit?.status === "Deleted";
    const markers = pendingMarkers();
    action.hidden = !unit || markers.length > 0 || !!pending;
    action.textContent = deleted ? "Restore" : "×";
    action.title = deleted ? "Restore pair" : "Remove pair from inventory";
    action.setAttribute?.("aria-label", action.title);
    $("#lifecycle-retry").hidden = !((markers.length > 0 && !pending) || (absent && !!pending));
    $("#lifecycle-retry").textContent = absent ? "Review again" : "Retry Sheet update";
    const linked = typeof unit?.stockx_listing_id === "string" && !!unit.stockx_listing_id.trim();
    $("#lifecycle-recheck").hidden = !linked || !!pending;
  }
  function pendingMarkers() {
    const value = unit?.sheet_pending_fields;
    const fields = Array.isArray(value) ? value : typeof value === "string" ? value.split(",").map(item => item.trim()).filter(Boolean) : [];
    return fields.filter(x => ["__delete__", "__restore__"].includes(x));
  }
  function displayReview(value, operation) {
    if (value?.scope !== scope || value.inventory_id !== id || value.operation !== operation ||
        value.unit?.inventory_id !== id || typeof value.review_token !== "string" || value.review_token.length > 2000 ||
        !Number.isInteger(value.expires_in_seconds) || !Array.isArray(value.warnings) || value.warnings.length > 12 ||
        !["remove_row", "restore_row", "verify_or_retry"].includes(value.sheet_action)) throw new Error("Lifecycle review did not match this unit.");
    reviewed = { operation, review_token: value.review_token, sheet_action: value.sheet_action };
    const summary = $("#lifecycle-summary"); summary.replaceChildren();
    const lines = [
      ["Inventory ID", id], ["Product", value.unit.product_name], ["Style", value.unit.style_code],
      ["Size", value.unit.size], ["Current status", value.unit.status],
      ["Sheet row action", value.sheet_action.replaceAll("_", " ")],
    ];
    for (const warning of value.warnings) lines.push(["Warning", SHORT(warning)]);
    for (const [label, content] of lines) {
      const row = document.createElement("p"), strong = document.createElement("strong");
      strong.textContent = `${label}: `; row.append(strong, document.createTextNode(content == null ? "Not recorded" : String(content))); summary.append(row);
    }
    $("#lifecycle-review-title").textContent = operation === "delete" ? "Remove this pair?" : "Confirm inventory change";
    $("#lifecycle-confirm").textContent = operation === "delete" ? "Remove pair" : operation === "restore" ? "Confirm Restore" : "Confirm Sheet retry";
    dialog.hidden = false;
    dialog.showModal?.();
    say("");
  }
  async function review(operation, reuseRequest = null) {
    if (busy || !csrf || !unit || pending && !reuseRequest) return;
    if (unit.stockx_listing_id && !proof) { say("Recheck the listing first."); return; }
    busy = true; hideReview();
    const currentReview = reviewGeneration;
    try {
      const body = { scope: scope, inventory_id: id, operation };
      if (unit.stockx_listing_id && proof) body.listing_proof = proof;
      const result = await call("review", body);
      if (currentReview !== reviewGeneration) return;
      displayReview(result, operation);
      if (reuseRequest) reviewed.reuse_request_id = reuseRequest;
    } catch (error) { say(SHORT(error.message) || "Could not review this unit.", true); }
    finally { busy = false; }
  }
  async function refresh() {
    const current = ++generation; panel.hidden = true;
    if (!ID.test(id || "") || /^INV-0+$/.test(id || "")) { say("Use an exact inventory ID.", true); return; }
    try {
      const [config, detail] = await Promise.all([
        call("config"), (() => { const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 20_000);
          return send(`/api/stock/${encodeURIComponent(id)}`, { credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" }, signal: controller.signal }).then(async response => {
          if (!response.ok) throw new Error("Could not load the saved unit.");
          let value; try { value = JSON.parse(await response.text()); } catch { throw new Error("Saved unit reply unreadable."); } return value;
        }).finally(() => clearTimeout(timeout)); })(),
      ]);
      if (current !== generation) return;
      if (config?.enabled === false) return;
      if (config?.enabled !== true || ! ["isolated_test", "business_rehearsal", "business"].includes(config.scope) || typeof config.csrf_token !== "string" ||
          !/^[A-Za-z0-9_-]{40,100}$/.test(config.csrf_token) || detail?.unit?.inventory_id !== id || (config.scope === "isolated_test" ? detail.mode !== "local_test" : detail.mode !== "business_readonly") || detail.read_only !== true) throw new Error("Lifecycle controls are unavailable.");
      scope = config.scope; csrf = config.csrf_token; unit = detail.unit;
      try { const saved = JSON.parse(storage.getItem(storageKey) || "null"); if (saved?.inventory_id === id && UUID.test(saved.request_id) && saved.operation && saved.payload?.scope === scope) pending = saved; } catch { pending = null; }
      panel.hidden = false; updateControls();
      if (pending) { $("#lifecycle-recovery").hidden = false; say("Last request didn't confirm."); }
      else say(unit.status === "Deleted" ? "Deleted. Restore keeps the same inventory ID." : "");
      if (removeFromOverview && !action.hidden && unit.status !== "Deleted") {
        removeFromOverview = false;
        panel.scrollIntoView?.({ block: "nearest" });
        await review("delete");
      }
    } catch (error) { if (current === generation) say(SHORT(error.message) || "Lifecycle controls unavailable.", true); }
  }
  action.addEventListener("click", () => { if (!busy && unit) void review(unit.status === "Deleted" ? "restore" : "delete"); });
  $("#lifecycle-recheck").addEventListener("click", async () => {
    if (busy || !unit) return; busy = true; proof = null; hideReview();
    try {
      const result = await call("recheck", { scope: scope, inventory_id: id });
      if (result.scope !== scope || result.inventory_id !== id || result.listing_state !== "inactive" || typeof result.listing_proof !== "string" || result.listing_proof.length > 2000) throw new Error("Listing is active or its state could not be verified. Delete remains blocked.");
      proof = result.listing_proof; say("Listing is inactive. You can continue.");
    } catch (error) { say(SHORT(error.message) || "Listing recheck failed. Delete remains blocked.", true); }
    finally { busy = false; }
  });
  $("#lifecycle-retry").addEventListener("click", () => {
    if (absent && pending) { absent = false; $("#lifecycle-recovery").hidden = true; updateControls(); void review(pending.operation, pending.request_id); }
    else void review("retry");
  });
  $("#lifecycle-cancel").addEventListener("click", hideReview);
  dialog.addEventListener("cancel", event => { event.preventDefault(); hideReview(); });
  $("#lifecycle-confirm").addEventListener("click", async () => {
    if (busy || !reviewed || pending && !reviewed.reuse_request_id) return;
    let requestId = reviewed.reuse_request_id || uuid().replaceAll("-", "");
    if (!UUID.test(requestId)) { say("Could not create a request ID.", true); return; }
    const payload = { scope: scope, inventory_id: id, operation: reviewed.operation, request_id: requestId, review_token: reviewed.review_token };
    const saved = { inventory_id: id, operation: reviewed.operation, request_id: requestId, payload };
    try { storage.setItem(storageKey, JSON.stringify(saved)); } catch { say("Session storage unavailable. Cannot safely confirm this write.", true); return; }
    pending = saved; absent = false; busy = true; hideReview(); $("#lifecycle-recovery").hidden = false; updateControls();
    try { await finish(await call("confirm", payload)); }
    catch (error) { say(`${SHORT(error.message)} Check the saved request before any retry.`, true); }
    finally { busy = false; reviewed = null; }
  });
  async function finish(result) {
    if (!pending || result?.scope !== scope || result.inventory_id !== id || result.request_id !== pending.request_id ||
        result.operation !== pending.operation || !["synced", "pending"].includes(result.mirror_state)) throw new Error("Saved result did not match. Check Activity.");
    if (result.mirror_state === "pending") say("Saved. Sheet update pending — tap Retry Sheet update.");
    else say("Saved.");
    // A confirmed response resolves this request; any mirror retry is a new, explicitly reviewed operation.
    try { storage.removeItem(storageKey); } catch {} pending = null; absent = false; $("#lifecycle-recovery").hidden = true;
    await refresh();
    if (result.mirror_state === "pending") say("Saved. Sheet update pending — tap Retry Sheet update.");
  }
  $("#lifecycle-check").addEventListener("click", async () => {
    if (busy || !pending) return; busy = true;
    try {
      const result = await call(`requests/${pending.request_id}`, null, true);
      if (!result) { absent = true; $("#lifecycle-recovery").hidden = true; updateControls(); say("It didn't save. Review again to retry."); return; }
      await finish(result);
    } catch (error) { say(`${SHORT(error.message)} No new write was sent.`, true); }
    finally { busy = false; }
  });
  return refresh();
}

if (typeof document !== "undefined" && document.querySelector("#inventory-lifecycle")) bootInventoryLifecycle({
  document, fetch: window.fetch.bind(window), storage: window.sessionStorage,
  uuid: () => window.crypto.randomUUID().replaceAll("-", ""),
});
