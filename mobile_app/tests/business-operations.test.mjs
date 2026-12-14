import test from "node:test";
import assert from "node:assert/strict";
import { bootBusinessOperations } from "../static/business-operations.mjs";

class Element {
  constructor() {
    this.textContent = ""; this.hidden = true; this.disabled = false; this.children = [];
    this.handlers = new Map();
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  replaceChildren() { this.children = []; }
  append(child) { this.children.push(child); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const request = "22222222222242228222222222222222";
const config = { enabled: true, scope: "business", actions: ["inventory_daily", "stockx_orders"],
  csrf_token: "a".repeat(43) };

function fixture(send, storage = new Map()) {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const app = bootBusinessOperations({
    document: { querySelector: get, createElement: () => new Element() }, fetch: send,
    storage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key) },
    randomUUID: () => "22222222-2222-4222-8222-222222222222" });
  return { app, get, storage };
}

test("controls stay hidden outside business scope", async () => {
  for (const body of [{ enabled: false }, { ...config, scope: "isolated_test" }, { ...config, actions: ["stockx_orders"] }]) {
    const view = fixture(async () => reply(body));
    await view.app.ready;
    assert.equal(view.get("#business-operations-controls").hidden, true);
  }
});

test("inventory sync needs a second click and sends one durable request", async () => {
  const calls = [];
  const view = fixture(async (...args) => {
    calls.push(args);
    return calls.length === 1 ? reply(config) : reply({ request_id: request, status: "running" }, 202);
  });
  await view.app.ready;
  assert.equal(view.get("#business-operations-controls").hidden, false);
  view.app.askSync();
  assert.equal(calls.length, 1);
  await view.app.runSync();
  assert.equal(calls[1][0], "/api/operations/manual/inventory_daily");
  assert.equal(calls[1][1].headers["X-CSRF-Token"], "a".repeat(43));
  assert.deepEqual(JSON.parse(calls[1][1].body), { scope: "business", request_id: request });
  assert.equal(view.storage.get("inventoryiq-business-sync-request"), request);
  await view.app.runSync();
  assert.equal(calls.length, 2, "a saved request blocks another until it is checked");
});

test("a lost sync reply keeps the request; busy refusal clears it", async () => {
  let fail = true;
  const view = fixture(async path => {
    if (path.endsWith("/config")) return reply(config);
    if (fail) throw new TypeError("network");
    return reply({ error: "Busy: the daily sync is still running; try again shortly" }, 409);
  });
  await view.app.ready;
  await view.app.runSync();
  assert.equal(view.storage.get("inventoryiq-business-sync-request"), request);
  view.storage.clear(); fail = false;
  await view.app.runSync();
  assert.equal(view.storage.has("inventoryiq-business-sync-request"), false);
  assert.match(view.get("#bo-sync-status").textContent, /Busy/);
});

test("listing links render as text and confirm sends the reviewed token once", async () => {
  const calls = [];
  const review = { scope: "business", eligible: true, review_token: "signed",
    linked: [{ inventory_id: "INV-000001", listing_id: "L-1", new_status: null }],
    unlinked_stale: [{ inventory_id: "INV-000002", listing_id: "OLD-<b>" }], issue_counts: { held: 1 } };
  const view = fixture(async (...args) => {
    calls.push(args);
    if (calls.length === 1) return reply(config);
    if (args[0].endsWith("/auto/review")) return reply({ ...review, unlinked_stale: [{ inventory_id: "INV-000002", listing_id: "OLD-1" }] });
    return reply({ request_id: request, status: "succeeded", summary: "Saved 1 links and removed 1." });
  });
  await view.app.ready;
  await view.app.reviewLinks();
  assert.equal(view.get("#bo-links-list").children.length, 2);
  assert.equal(view.get("#bo-links-confirm").hidden, false);
  await view.app.confirmLinks();
  assert.deepEqual(JSON.parse(calls[2][1].body), { scope: "business", request_id: request, review_token: "signed" });
  await view.app.confirmLinks();
  assert.equal(calls.length, 3);
  assert.match(view.get("#bo-links-status").textContent, /succeeded/);
});

test("an invalid link review cannot be confirmed", async () => {
  const view = fixture(async path => path.endsWith("/config") ? reply(config) :
    reply({ scope: "business", eligible: true, review_token: "t", linked: [{ inventory_id: "bad", listing_id: "L-1" }],
      unlinked_stale: [], issue_counts: {} }));
  await view.app.ready;
  await view.app.reviewLinks();
  assert.equal(view.get("#bo-links-confirm").hidden, true);
});
