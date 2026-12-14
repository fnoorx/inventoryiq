// Business-only controls: inventory sync now (= !syncnow) and automatic
// listing links (= !linklisting apply). Hidden unless the server injects them.
const REQUEST = /^[0-9a-f]{32}$/;
const ID = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const LISTING = /^[A-Za-z0-9_-]{1,128}$/;
const STATUSES = ["running", "succeeded", "failed", "skipped", "needs_review"];
const SYNC_KEY = "inventoryiq-business-sync-request";
const LINKS_KEY = "inventoryiq-business-links-request";

async function reply(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Unavailable. Check Activity first.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Unreadable reply. Check Activity first."); }
  if (!response.ok) {
    throw new Error(typeof body?.error === "string" && body.error.length <= 200 ? body.error :
      "Failed. Check Activity first.");
  }
  return body;
}

export function bootBusinessOperations({ document, fetch: send, storage, randomUUID }) {
  const $ = selector => document.querySelector(selector);
  const panel = $("#business-operations-controls");
  if (!panel) return null;
  const sync = { run: $("#bo-sync-run"), confirm: $("#bo-sync-confirm"), check: $("#bo-sync-check"),
    status: $("#bo-sync-status") };
  const links = { review: $("#bo-links-review"), list: $("#bo-links-list"), confirm: $("#bo-links-confirm"),
    check: $("#bo-links-check"), status: $("#bo-links-status") };
  let csrf = null, busy = false, linksToken = null;

  const get = path => send(path, { method: "GET", credentials: "same-origin", cache: "no-store",
    headers: { "X-Scan-Request": "1" } });
  const post = (path, body) => send(path, { method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": csrf },
    body: JSON.stringify({ scope: "business", ...body }) });
  const saved = key => { try { const v = storage.getItem(key); return REQUEST.test(v || "") ? v : null; } catch { return null; } };
  const remember = (key, value) => { try { storage.setItem(key, value); return true; } catch { return false; } };
  const forget = key => { try { storage.removeItem(key); } catch { /* status stays checkable */ } };
  const newRequest = () => { const id = randomUUID().replaceAll("-", ""); return REQUEST.test(id) ? id : null; };
  const said = (status, text) => { status.textContent = text; };

  async function configure() {
    panel.hidden = true;
    try {
      const body = await reply(await get("/api/operations/manual/config"));
      if (body?.enabled !== true || body.scope !== "business" || !Array.isArray(body.actions) ||
          !body.actions.includes("inventory_daily") || typeof body.csrf_token !== "string" ||
          !/^[A-Za-z0-9_-]{40,100}$/.test(body.csrf_token)) return;
      csrf = body.csrf_token; panel.hidden = false;
      const syncPending = saved(SYNC_KEY), linksPending = saved(LINKS_KEY);
      sync.check.hidden = !syncPending; links.check.hidden = !linksPending;
      if (syncPending || linksPending || new URLSearchParams(globalThis.location?.search || "").get("task") === "sync") {
        panel.open = true;
        if (!syncPending && !linksPending) panel.scrollIntoView?.({block:"start"});
      }
      said(sync.status, syncPending ? "Check the last sync first." : "");
      said(links.status, linksPending ? "Check the last link request first." : "");
    } catch { panel.hidden = true; }
  }

  function askSync() {
    if (!csrf || busy) return;
    if (saved(SYNC_KEY)) { said(sync.status, "Check the last sync first."); return; }
    sync.confirm.hidden = false;
    said(sync.status, "Syncs the Sheet and listing links. Unclear matches are held.");
  }
  async function runSync() {
    if (!csrf || busy || saved(SYNC_KEY)) return;
    const requestId = newRequest();
    if (!requestId || !remember(SYNC_KEY, requestId)) {
      said(sync.status, "Turn on browser storage first."); return;
    }
    busy = true; sync.confirm.hidden = true; sync.check.hidden = false;
    try {
      const body = await reply(await post("/api/operations/manual/inventory_daily", { request_id: requestId }));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) throw new Error("Invalid reply. Tap Check if it saved.");
      said(sync.status, `Sync ${body.status.replaceAll("_", " ")}.`);
    } catch (error) {
      // Busy refusals save nothing; any other failure keeps the request for checking.
      if (/^Busy:/.test(error.message)) { forget(SYNC_KEY); sync.check.hidden = true; }
      said(sync.status, error.message);
    } finally { busy = false; }
  }
  async function checkSync() {
    const requestId = saved(SYNC_KEY);
    if (!requestId || busy) return;
    busy = true;
    try {
      const body = await reply(await get(`/api/operations/manual/${requestId}`));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) throw new Error("Couldn't read status. Check Activity.");
      said(sync.status, `Sync ${body.status.replaceAll("_", " ")}.${typeof body.summary === "string" ? ` ${body.summary}` : ""}`);
      if (body.status !== "running") { forget(SYNC_KEY); sync.check.hidden = true; }
    } catch (error) { said(sync.status, error.message); }
    finally { busy = false; }
  }

  async function reviewLinks() {
    if (!csrf || busy) return;
    if (saved(LINKS_KEY)) { said(links.status, "Check the last link request first."); return; }
    busy = true; linksToken = null; links.confirm.hidden = true; links.list.replaceChildren();
    said(links.status, "Reading StockX listings…");
    try {
      const body = await reply(await post("/api/operations/listing-links/auto/review", {}));
      const rows = [...(body?.linked || []).map(e => [e, "link"]), ...(body?.unlinked_stale || []).map(e => [e, "unlink"])];
      if (body?.scope !== "business" || typeof body.eligible !== "boolean" || rows.length > 200 ||
          rows.some(([e]) => !ID.test(e?.inventory_id || "") || !LISTING.test(e?.listing_id || ""))) throw new Error("Link review was invalid.");
      for (const [entry, kind] of rows) {
        const item = document.createElement("li");
        const product = body.products?.[entry.inventory_id];
        const label = [product?.product_name || "Unknown product", product?.size ? `Size ${product.size}` : "", product?.style_code].filter(Boolean).join(" · ");
        item.textContent = kind === "link"
          ? `${label}: connect listing ${entry.listing_id}${entry.new_status ? ` (status → ${entry.new_status})` : ""}`
          : `${label}: remove stale link ${entry.listing_id}`;
        const reference = document.createElement("small"); reference.textContent = entry.inventory_id; item.append(reference);
        links.list.append(item);
      }
      const issues = Object.values(body.issue_counts || {}).reduce((sum, n) => sum + (Number.isSafeInteger(n) ? n : 0), 0);
      if (!body.eligible || typeof body.review_token !== "string") {
        said(links.status, rows.length ? "Too many to review here." : `No links to save.${issues ? ` ${issues} listings or units need review.` : ""}`);
        return;
      }
      linksToken = body.review_token; links.confirm.hidden = false;
      said(links.status, `Review ${rows.length} changes.${issues ? ` ${issues} listings or units are held and will not change.` : ""} Confirm to save them.`);
    } catch (error) { said(links.status, error.message); }
    finally { busy = false; }
  }
  async function confirmLinks() {
    if (!csrf || busy || !linksToken || saved(LINKS_KEY)) return;
    const requestId = newRequest();
    if (!requestId || !remember(LINKS_KEY, requestId)) {
      said(links.status, "Turn on browser storage first."); return;
    }
    const token = linksToken; linksToken = null;
    busy = true; links.confirm.hidden = true; links.check.hidden = false;
    said(links.status, "Saving…");
    try {
      const body = await reply(await post("/api/operations/listing-links/auto/confirm", { request_id: requestId, review_token: token }));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) throw new Error("Invalid reply. Tap Check if it saved.");
      said(links.status, `Listing links ${body.status.replaceAll("_", " ")}.${typeof body.summary === "string" ? ` ${body.summary}` : ""}`);
      forget(LINKS_KEY); links.check.hidden = true;
    } catch (error) {
      // A refused review (changed plan or busy) saves nothing.
      if (/^(Busy:|StockX listings or inventory changed|Review again)/.test(error.message)) { forget(LINKS_KEY); links.check.hidden = true; }
      said(links.status, error.message);
    } finally { busy = false; }
  }
  async function checkLinks() {
    const requestId = saved(LINKS_KEY);
    if (!requestId || busy) return;
    busy = true;
    try {
      const body = await reply(await get(`/api/operations/listing-links/requests/${requestId}`));
      if (body?.request_id !== requestId || !STATUSES.includes(body.status)) throw new Error("Couldn't read status. Check Activity.");
      said(links.status, `Listing links ${body.status.replaceAll("_", " ")}.${typeof body.summary === "string" ? ` ${body.summary}` : ""}`);
      if (body.status !== "running") { forget(LINKS_KEY); links.check.hidden = true; }
    } catch (error) { said(links.status, error.message); }
    finally { busy = false; }
  }

  sync.run.addEventListener("click", askSync);
  sync.confirm.addEventListener("click", () => { void runSync(); });
  sync.check.addEventListener("click", () => { void checkSync(); });
  links.review.addEventListener("click", () => { void reviewLinks(); });
  links.confirm.addEventListener("click", () => { void confirmLinks(); });
  links.check.addEventListener("click", () => { void checkLinks(); });
  const ready = configure();
  return { ready, askSync, runSync, checkSync, reviewLinks, confirmLinks, checkLinks };
}

if (typeof document !== "undefined" && document.querySelector("#business-operations-controls")) {
  bootBusinessOperations({ document, fetch, storage: window.localStorage, randomUUID: () => crypto.randomUUID() });
}
