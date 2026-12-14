import test from "node:test";
import assert from "node:assert/strict";
import { bootManualOrderSync } from "../static/manual-order-sync.mjs";

class Element {
  constructor() {
    this.textContent = ""; this.hidden = true; this.disabled = false;
    this.handlers = new Map(); this.classList = { toggle() {} };
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const request = "22222222222242228222222222222222";
const config = { enabled: true, scope: "isolated_test", actions: ["inventory_daily", "stockx_orders", "repricer_shadow"],
  csrf_token: "a".repeat(43) };
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(send, storage = new Map()) {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const app = bootManualOrderSync({ document: { querySelector: get }, fetch: send,
    storage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key) },
    randomUUID: () => "22222222-2222-4222-8222-222222222222" });
  return { app, get, storage };
}

test("test order sync stays hidden unless isolated action is configured", async () => {
  for (const body of [{ enabled: false }, { ...config, scope: "production" },
    { ...config, actions: ["inventory_daily"] }]) {
    const calls = [];
    const view = fixture(async (...args) => { calls.push(args); return reply(body); });
    await flush();
    assert.equal(calls.length, 1);
    assert.equal(calls[0][1].method, "GET");
    assert.equal(view.get("#manual-order-sync-controls").hidden, true);
  }
});

test("review and confirm send only one isolated order sync request", async () => {
  const calls = [];
  const view = fixture(async (...args) => {
    calls.push(args);
    return reply(calls.length === 1 ? config : { request_id: request, status: "running" },
      calls.length === 1 ? 200 : 202);
  });
  await flush();
  assert.equal(view.get("#manual-order-sync-controls").hidden, false);
  assert.equal(calls.length, 1);
  view.app.review();
  assert.equal(calls.length, 1);
  assert.equal(view.get("#manual-orders-confirm").hidden, false);
  assert.match(view.get("#manual-orders-review-summary").textContent, /fake StockX order sync/);
  await view.app.confirm();
  assert.equal(calls.length, 2);
  assert.equal(calls[1][0], "/api/operations/manual/stockx_orders");
  assert.equal(calls[1][1].headers["X-CSRF-Token"], "a".repeat(43));
  assert.deepEqual(JSON.parse(calls[1][1].body), { scope: "isolated_test", request_id: request });
  assert.equal(view.storage.values().next().value, request);
  await view.app.confirm();
  assert.equal(calls.length, 2);
});

test("lost response recovers saved status without another POST", async () => {
  let posted = 0;
  const storage = new Map();
  const first = fixture(async (url) => {
    if (url.endsWith("/config")) return reply(config);
    posted++; throw new Error("reply lost");
  }, storage);
  await flush(); first.app.review(); await first.app.confirm();
  assert.equal(posted, 1);
  const second = fixture(async url => url.endsWith("/config") ? reply(config) :
    reply({ request_id: request, status: "needs_review", detail: "Bearer SECRET" }), storage);
  await flush();
  assert.equal(second.get("#manual-orders-check").hidden, false);
  await second.app.check();
  assert.match(second.get("#manual-orders-status").textContent, /needs review.*Activity/);
  assert.doesNotMatch(second.get("#manual-orders-status").textContent, /Bearer|SECRET/);
  assert.equal(posted, 1);
  assert.equal(storage.size, 0);
});

test("browser storage failure prevents dispatch", async () => {
  const calls = [];
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const app = bootManualOrderSync({ document: { querySelector: get }, fetch: async (...args) => {
    calls.push(args); return reply(config);
  }, storage: { getItem: () => null, setItem: () => { throw new Error("blocked"); } },
  randomUUID: () => "22222222-2222-4222-8222-222222222222" });
  await flush(); app.review(); await app.confirm();
  assert.equal(calls.length, 1);
  assert.match(get("#manual-orders-status").textContent, /Browser storage is unavailable/);
});
