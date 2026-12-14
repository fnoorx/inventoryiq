const KEY = "inventoryiq-test-listing-link";
const UUID = /^[a-f0-9]{32}$/;
const ID = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const LISTING = /^[A-Za-z0-9_-]{1,128}$/;
const SCOPES = ["isolated_test", "business"];

export function bootListingLinks({ document, fetch: send, storage, randomUUID }) {
  const $ = value => document.querySelector(value);
  const panel = $("#listing-links-controls"), inventory = $("#listing-links-inventory");
  if (!panel) return;
  const listing = $("#listing-links-listing"), reviewButton = $("#listing-links-review");
  const confirmButton = $("#listing-links-confirm"), checkButton = $("#listing-links-check");
  const summary = $("#listing-links-summary"), status = $("#listing-links-status");
  let csrf = null, scope = null, reviewed = null, pending = null, busy = false;
  const say = message => { status.textContent = message; };
  async function call(path, body) {
    const response = await send(`/api/operations/listing-links/${path}`, {
      method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
      headers: { "X-Scan-Request": "1", ...(body ? {
        "Content-Type": "application/json", "X-CSRF-Token": csrf,
      } : {}) }, ...(body ? { body: JSON.stringify({ scope, ...body }) } : {}),
    });
    if (response.status === 401) throw new Error("Sign-in expired. Reload InventoryIQ.");
    if (!(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Test listing reply unavailable. Check Activity.");
    let value;
    try { value = JSON.parse(await response.text()); }
    catch { throw new Error("Test listing reply unreadable. Check Activity."); }
    if (!response.ok) throw new Error(typeof value?.error === "string" && value.error.length < 200 ? value.error : "Test listing request failed. Check Activity.");
    return value;
  }
  function showResult(value) {
    if (!pending || value?.request_id !== pending.request_id || value.inventory_id !== pending.inventory_id ||
        value.listing_id !== pending.listing_id || !["succeeded", "needs_review"].includes(value.status)) {
      throw new Error("Saved link result did not match this request. Check Activity.");
    }
    say(`Test listing link ${value.status.replaceAll("_", " ")}. See Activity for the saved outcome.`);
    if (value.status === "succeeded") {
      try { storage.removeItem(KEY); } catch { /* Saved success is safe to recheck. */ }
      pending = null; checkButton.hidden = true;
    }
  }
  async function configure() {
    panel.hidden = true;
    try {
      const value = await call("config");
      if (value?.enabled === false) return;
      if (value?.enabled !== true || !SCOPES.includes(value.scope) || typeof value.csrf_token !== "string" ||
          !/^[A-Za-z0-9_-]{40,100}$/.test(value.csrf_token)) throw new Error("Test link configuration invalid.");
      csrf = value.csrf_token; scope = value.scope; panel.hidden = false;
      try {
        const saved = JSON.parse(storage.getItem(KEY) || "null");
        if (saved && UUID.test(saved.request_id) && ID.test(saved.inventory_id) && LISTING.test(saved.listing_id)) pending = saved;
      } catch { /* A new request still requires working storage. */ }
      checkButton.hidden = !pending;
      say(pending ? "A saved test request needs its outcome checked before another link." : "Review one copied listing and test inventory ID.");
    } catch (error) { say(error.message); }
  }
  reviewButton.addEventListener("click", async () => {
    if (busy || !csrf || pending) return;
    const inventoryId = inventory.value.trim(), listingId = listing.value.trim();
    if (!ID.test(inventoryId) || /^INV-0+$/.test(inventoryId) || !LISTING.test(listingId)) {
      say("Enter an exact inventory ID and copied listing ID."); return;
    }
    busy = true; reviewed = null; confirmButton.hidden = true;
    try {
      const value = await call("review", { inventory_id: inventoryId, listing_id: listingId });
      if (value?.scope !== scope || value.inventory_id !== inventoryId || value.listing_id !== listingId ||
          !Array.isArray(value.changes) || value.changes.length > 4 || typeof value.review_token !== "string" ||
          value.review_token.length > 2000 || value.expires_in_seconds !== 600) throw new Error("Test link review invalid.");
      reviewed = { inventory_id: inventoryId, listing_id: listingId, review_token: value.review_token };
      summary.textContent = value.changes.map(change => `${change.inventory_id}: ${change.field}, ${change.old_value ?? "unlinked"} → ${change.new_value ?? "unlinked"}`).join("\n");
      summary.hidden = false; confirmButton.hidden = false;
      say("Review every changed unit and status, then confirm the test association.");
    } catch (error) { say(error.message); }
    finally { busy = false; }
  });
  confirmButton.addEventListener("click", async () => {
    if (busy || !reviewed || pending) return;
    const requestId = randomUUID().replaceAll("-", "");
    if (!UUID.test(requestId)) { say("Could not create a request UUID."); return; }
    const saved = { inventory_id: reviewed.inventory_id, listing_id: reviewed.listing_id, request_id: requestId };
    try { storage.setItem(KEY, JSON.stringify(saved)); }
    catch { say("Enable browser storage to recover a lost response before confirming."); return; }
    pending = saved; busy = true; confirmButton.hidden = true; checkButton.hidden = false;
    try { showResult(await call("confirm", { ...reviewed, request_id: requestId })); }
    catch (error) { say(`${error.message} Check the saved outcome before another request.`); }
    finally { reviewed = null; busy = false; }
  });
  checkButton.addEventListener("click", async () => {
    if (busy || !pending) return;
    busy = true;
    try { showResult(await call(`requests/${pending.request_id}`)); }
    catch (error) { say(error.message); }
    finally { busy = false; }
  });
  for (const input of [inventory, listing]) input.addEventListener("input", () => {
    reviewed = null; confirmButton.hidden = true; summary.hidden = true;
  });
  return configure();
}

if (typeof window !== "undefined" && typeof document !== "undefined") bootListingLinks({
  document, fetch: window.fetch.bind(window), storage: window.localStorage,
  randomUUID: () => window.crypto.randomUUID(),
});
