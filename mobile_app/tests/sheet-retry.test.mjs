import test from "node:test";
import assert from "node:assert/strict";
import { bootSheetRetry } from "../static/sheet-retry.mjs";

class Element {
  constructor() {
    this.value = ""; this.textContent = ""; this.hidden = true; this.disabled = false;
    this.handlers = new Map(); this.classList = { toggle() {} };
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const request = "11111111111141118111111111111111";
const config = { enabled: true, scope: "isolated_test", csrf_token: "a".repeat(43) };
const review = { scope: "isolated_test", inventory_id: "INV-000001", sheet_sync_status: "retry_pending",
  sheet_pending_fields: "status", review_token: "signed-review", expires_in_seconds: 600 };
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(send, storage = new Map()) {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const browserStorage = { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) };
  const app = bootSheetRetry({ document: { querySelector: get }, fetch: send, storage: browserStorage,
    randomUUID: () => "11111111-1111-4111-8111-111111111111" });
  return { app, get, storage };
}

test("disabled server leaves all test retry controls hidden", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return reply({ enabled: false }); });
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].method, "GET");
  assert.equal(view.get("#sheet-retry-test-controls").hidden, true);
});

test("exact ID review and second click submit one durable test request", async () => {
  const calls = [];
  const view = fixture(async (...args) => {
    calls.push(args);
    if (calls.length === 1) return reply(config);
    if (calls.length === 2) return reply(review);
    if (calls.length === 3) return reply({ request_id: request, status: "running" }, 202);
    return reply({ request_id: request, status: "succeeded" });
  });
  await flush();
  assert.equal(view.get("#sheet-retry-test-controls").hidden, false);
  view.get("#sheet-retry-id").value = "INV-000001";
  await view.app.review();
  assert.equal(calls.length, 2);
  assert.deepEqual(JSON.parse(calls[1][1].body), { scope: "isolated_test", inventory_id: "INV-000001" });
  assert.equal(view.get("#sheet-retry-confirm").hidden, false);
  assert.match(view.get("#sheet-retry-review-summary").textContent, /saved database state, not a fresh Sheet check/);
  await view.app.confirm();
  assert.equal(calls.length, 3);
  assert.equal(calls[2][1].headers["X-CSRF-Token"], "a".repeat(43));
  assert.deepEqual(JSON.parse(calls[2][1].body), { scope: "isolated_test", inventory_id: "INV-000001",
    request_id: request, review_token: "signed-review" });
  assert.match(view.storage.values().next().value, new RegExp(request));
  await view.app.check();
  assert.match(view.get("#sheet-retry-status").textContent, /succeeded.*Activity/);
});

test("lost reply preserves request ID and reload checks status without resubmitting", async () => {
  const storage = new Map(); let posted = 0;
  const first = fixture(async (url, options) => {
    if (url.endsWith("/config")) return reply(config);
    if (url.endsWith("/review")) return reply(review);
    if (options.method === "POST") { posted++; throw new Error("lost response"); }
    return reply({ request_id: request, status: "needs_review" });
  }, storage);
  await flush(); first.get("#sheet-retry-id").value = "INV-000001";
  await first.app.review(); await first.app.confirm();
  assert.equal(posted, 1);
  const second = fixture(async (url) => url.endsWith("/config") ? reply(config) :
    reply({ request_id: request, status: "needs_review" }), storage);
  await flush();
  assert.equal(second.get("#sheet-retry-check").hidden, false);
  await second.app.check();
  assert.match(second.get("#sheet-retry-status").textContent, /needs review/);
  assert.equal(posted, 1);
});

test("invalid ID and blocked browser storage prevent fake Sheet callback", async () => {
  const calls = [];
  const blocked = { getItem: () => null, setItem: () => { throw new Error("disabled"); } };
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const app = bootSheetRetry({ document: { querySelector: get }, fetch: async (url, options) => {
    calls.push([url, options]); return reply(url.endsWith("/config") ? config : review);
  }, storage: blocked, randomUUID: () => "11111111-1111-4111-8111-111111111111" });
  await flush(); get("#sheet-retry-id").value = "INV-0";
  await app.review(); assert.equal(calls.length, 1);
  get("#sheet-retry-id").value = "INV-000001";
  await app.review(); await app.confirm();
  assert.equal(calls.length, 2);
  assert.match(get("#sheet-retry-status").textContent, /Browser storage is unavailable/);
});
