import test from "node:test";
import assert from "node:assert/strict";
import { bootInventoryLifecycle } from "../static/inventory-lifecycle.mjs";

class Element {
  constructor() { this.hidden = false; this.children = []; this.handlers = new Map(); this.textContent = ""; this.classList = { toggle() {} }; }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  click(name = "click") { return this.handlers.get(name)?.(); }
}
const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
const unit = (patch = {}) => ({ inventory_id: "INV-000001", status: "Inventory", product_name: "Shoe", style_code: "S-1", size: "9", stockx_listing_id: null, sheet_pending_fields: "", ...patch });
const config = { enabled: true, scope: "isolated_test", csrf_token: "x".repeat(40) };
const detail = (u = unit()) => ({ mode: "local_test", read_only: true, unit: u });
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture({ send, u = unit(), enabled = true } = {}) {
  const nodes = new Map(), storageMap = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const storage = { getItem: key => storageMap.get(key) || null, setItem: (key, value) => storageMap.set(key, value), removeItem: key => storageMap.delete(key) };
  const calls = [];
  const transport = send || (async (url, options = {}) => {
    calls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (url.endsWith("/config")) return json(enabled ? config : { enabled: false });
    if (url.includes("/api/stock/")) return json(detail(u));
    if (url.endsWith("/recheck")) return json({ scope: "isolated_test", inventory_id: "INV-000001", listing_state: "inactive", listing_proof: "proof" });
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", operation: calls.at(-1).body.operation, unit: u,
      sheet_action: calls.at(-1).body.operation === "delete" ? "remove_row" : "verify_or_retry", review_token: "review", expires_in_seconds: 60, warnings: ["Exact row only"] });
    if (url.endsWith("/confirm")) return json({ scope: "isolated_test", inventory_id: "INV-000001", operation: calls.at(-1).body.operation,
      request_id: calls.at(-1).body.request_id, mirror_state: "synced", status: "Deleted" });
    if (url.includes("/requests/")) return json({}, 404);
    throw new Error(`Unexpected ${url}`);
  });
  const app = bootInventoryLifecycle({ document: { querySelector: get, createElement: () => new Element(), createTextNode: text => ({ textContent: text }) },
    fetch: transport, location: { pathname: "/stock/INV-000001" }, storage, uuid: () => "a".repeat(32) });
  return { app, get, calls, storageMap };
}

test("disabled config keeps the lifecycle card hidden", async () => {
  const view = fixture({ enabled: false }); await view.app;
  assert.equal(view.get("#inventory-lifecycle").hidden, true);
});

test("Delete requires review then explicit confirmation with CSRF and request header", async () => {
  const view = fixture(); await view.app;
  assert.equal(view.get("#lifecycle-action").textContent, "×");
  await view.get("#lifecycle-action").click(); await flush();
  assert.equal(view.calls.filter(call => call.options.method === "POST").length, 1);
  assert.equal(view.get("#lifecycle-summary").children.length > 0, true);
  const review = view.calls.find(call => call.url.endsWith("/review"));
  assert.equal(review.body.operation, "delete"); assert.equal(review.options.headers["X-Scan-Request"], "1");
  assert.equal(review.options.headers["Origin"], undefined);
  assert.equal(view.calls.some(call => call.url.endsWith("/confirm")), false);
  await view.get("#lifecycle-confirm").click(); await flush();
  const confirm = view.calls.find(call => call.url.endsWith("/confirm"));
  assert.equal(confirm.body.request_id, "a".repeat(32)); assert.equal(confirm.options.headers["X-CSRF-Token"], config.csrf_token);
  assert.equal(confirm.options.headers["X-Scan-Request"], "1");
});

test("linked listing requires inactive recheck proof and no provider mutation is sent", async () => {
  const view = fixture({ u: unit({ stockx_listing_id: "linked" }) }); await view.app;
  await view.get("#lifecycle-recheck").click(); await flush();
  assert.match(view.get("#lifecycle-status").textContent, /Listing is inactive/);
  await view.get("#lifecycle-action").click(); await flush();
  const body = view.calls.find(call => call.url.endsWith("/review")).body;
  assert.equal(body.listing_proof, "proof");
  assert.equal(view.calls.some(call => /stockx|marketplace/i.test(call.url)), false);
});

test("Deleted unit offers Restore and renders provider strings as text", async () => {
  const dangerous = "<img src=x onerror=alert(1)>";
  const view = fixture({ u: unit({ status: "Deleted", product_name: dangerous }) }); await view.app;
  assert.equal(view.get("#lifecycle-action").textContent, "Restore");
  await view.get("#lifecycle-action").click(); await flush();
  const rendered = view.get("#lifecycle-summary").children.flatMap(row => row.children).map(node => node.textContent).join(" ");
  assert.match(rendered, /<img src=x/); assert.equal(view.get("#lifecycle-summary").innerHTML, undefined);
  assert.equal(view.calls.find(call => call.url.endsWith("/review")).body.operation, "restore");
});

test("comma-separated mirror marker hides Delete and exposes only explicit reviewed retry", async () => {
  const view = fixture({ u: unit({ sheet_pending_fields: "sheet_sync_status,__delete__,receipt_reference" }) }); await view.app;
  assert.equal(view.get("#lifecycle-retry").hidden, false);
  assert.equal(view.get("#lifecycle-action").hidden, true);
  await view.get("#lifecycle-retry").click(); await flush();
  assert.equal(view.calls.find(call => call.url.endsWith("/review")).body.operation, "retry");
  assert.equal(view.calls.some(call => call.url.endsWith("/confirm")), false);
});

test("lost confirmation checks status first and a 404 requires reviewed retry with same UUID", async () => {
  let confirmed = false; const viewCalls = [];
  const view = fixture({ send: async (url, options = {}) => {
    viewCalls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (url.endsWith("/config")) return json(config);
    if (url.includes("/api/stock/")) return json(detail(unit()));
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", operation: viewCalls.at(-1).body.operation, unit: unit(),
      sheet_action: "remove_row", review_token: "retry-review", expires_in_seconds: 60, warnings: [] });
    if (url.endsWith("/confirm")) { confirmed = true; return new Response("gateway timeout", { status: 502 }); }
    if (url.includes("/requests/")) return json({ error: "Not found" }, 404);
    throw new Error(`Unexpected ${url}`);
  } });
  await view.app;
  await view.get("#lifecycle-action").click(); await flush();
  await view.get("#lifecycle-confirm").click(); await flush();
  assert.equal(confirmed, true);
  assert.match(view.get("#lifecycle-status").textContent, /Check the saved request/);
  await view.get("#lifecycle-check").click(); await flush();
  assert.equal(view.get("#lifecycle-retry").hidden, false);
  const confirms = viewCalls.filter(call => call.url.endsWith("/confirm"));
  assert.equal(confirms.length, 1, "404 does not write automatically");
  await view.get("#lifecycle-retry").click(); await flush();
  const reviews = viewCalls.filter(call => call.url.endsWith("/review"));
  assert.equal(reviews.length, 2);
  assert.equal(reviews[1].body.operation, "delete", "review repeats the original operation");
  await view.get("#lifecycle-confirm").click(); await flush();
  assert.equal(viewCalls.filter(call => call.url.endsWith("/confirm"))[1].body.request_id, "a".repeat(32));
});

test("linked Deleted units recheck and include proof in Restore review", async () => {
  const view = fixture({ u: unit({ status: "Deleted", stockx_listing_id: "linked" }) }); await view.app;
  assert.equal(view.get("#lifecycle-recheck").hidden, false);
  await view.get("#lifecycle-action").click(); await flush();
  assert.equal(view.calls.some(call => call.url.endsWith("/review")), false);
  await view.get("#lifecycle-recheck").click(); await flush();
  await view.get("#lifecycle-action").click(); await flush();
  const body = view.calls.find(call => call.url.endsWith("/review")).body;
  assert.equal(body.operation, "restore"); assert.equal(body.listing_proof, "proof");
});

test("uncertain requests use independent per-inventory session keys", async () => {
  const storage = new Map();
  const calls = [];
  const send = async (url, options = {}) => {
    calls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (url.endsWith("/config")) return json(config);
    if (url.includes("/api/stock/")) { const id = decodeURIComponent(url.split("/").at(-1)); return json({ mode: "local_test", read_only: true, unit: unit({ inventory_id: id }) }); }
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: calls.at(-1).body.inventory_id, operation: "delete",
      unit: unit({ inventory_id: calls.at(-1).body.inventory_id }), sheet_action: "remove_row", review_token: "token", expires_in_seconds: 60, warnings: [] });
    if (url.endsWith("/confirm")) return new Response("gateway timeout", { status: 502 });
    throw new Error(url);
  };
  const make = id => {
    const nodes = new Map(), get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
    const sessionStorage = { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) };
    return { get, app: bootInventoryLifecycle({ document: { querySelector: get, createElement: () => new Element(), createTextNode: text => ({ textContent: text }) },
      fetch: send, location: { pathname: `/stock/${id}` }, storage: sessionStorage, uuid: () => id === "INV-000001" ? "a".repeat(32) : "b".repeat(32) }) };
  };
  const one = make("INV-000001"), two = make("INV-000002"); await Promise.all([one.app, two.app]);
  for (const view of [one, two]) { await view.get("#lifecycle-action").click(); await flush(); await view.get("#lifecycle-confirm").click(); await flush(); }
  assert.deepEqual([...storage.keys()].sort(), ["inventoryiq-lifecycle-v1:INV-000001", "inventoryiq-lifecycle-v1:INV-000002"]);
});

test("detail parsing uses response text and every network request has an abort signal", async () => {
  const signals = [];
  const view = fixture({ send: async (url, options = {}) => {
    signals.push(options.signal);
    if (url.endsWith("/config")) return json(config);
    const response = json(detail()); response.json = () => { throw new Error("Safari response.json failure"); };
    return response;
  } });
  await view.app;
  assert.ok(signals.length >= 2);
  assert.ok(signals.every(signal => signal instanceof AbortSignal));
  assert.equal(view.get("#lifecycle-action").hidden, false);
});

test("confirmed pending mirror remains visible after refresh", async () => {
  let confirmSent = false;
  const view = fixture({ send: async (url, options = {}) => {
    if (url.endsWith("/config")) return json(config);
    if (url.includes("/api/stock/")) return json(detail(unit({ sheet_pending_fields: confirmSent ? "__delete__" : "" })));
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", operation: "delete", unit: unit(),
      sheet_action: "remove_row", review_token: "token", expires_in_seconds: 60, warnings: [] });
    if (url.endsWith("/confirm")) { confirmSent = true; const body = JSON.parse(options.body); return json({ scope: "isolated_test", inventory_id: body.inventory_id,
      operation: body.operation, request_id: body.request_id, mirror_state: "pending", status: "Deleted" }); }
    throw new Error(url);
  } });
  await view.app; await view.get("#lifecycle-action").click(); await flush();
  await view.get("#lifecycle-confirm").click(); await flush();
  assert.match(view.get("#lifecycle-status").textContent, /Sheet update pending/);
  assert.equal(view.get("#lifecycle-retry").hidden, false);
  assert.equal(view.get("#lifecycle-action").hidden, true);
});

test("cancel invalidates an in-flight review so its late token cannot be confirmed", async () => {
  let finishReview;
  const view = fixture({ send: async (url, options = {}) => {
    if (url.endsWith("/config")) return json(config);
    if (url.includes("/api/stock/")) return json(detail());
    if (url.endsWith("/review")) return new Promise(resolve => { finishReview = () => resolve(json({ scope: "isolated_test", inventory_id: "INV-000001",
      operation: "delete", unit: unit(), sheet_action: "remove_row", review_token: "late-token", expires_in_seconds: 60, warnings: [] })); });
    throw new Error(url);
  } });
  await view.app;
  const reviewPromise = view.get("#lifecycle-action").click();
  await flush();
  await view.get("#lifecycle-cancel").click();
  finishReview();
  await reviewPromise; await flush();
  assert.equal(view.get("#lifecycle-review").hidden, true);
  assert.equal(view.get("#lifecycle-confirm").handlers.has("click"), true);
  await view.get("#lifecycle-confirm").click(); await flush();
  assert.equal(view.calls.some(call => call.url.endsWith("/confirm")), false);
});
