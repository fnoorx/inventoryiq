import test from "node:test";
import assert from "node:assert/strict";
import { bootOperations, bootRepricerPreview, readOperationsResponse } from "../static/operations.mjs";

class Element {
  constructor() {
    this.children = []; this.handlers = new Map(); this.textContent = "";
    this.classList = { add() {}, remove() {} };
  }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const response = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const result = () => ({
  read_only: true, captured_at: "2026-11-14T12:00:00+00:00",
  sheet_sync: { available: true, counts: { synced: 2, pending: 1, retry_pending: 3, unknown: 0 }, pending_ids: ["INV-000003"], more_pending: false },
  repricer: { available: true, enabled: false, changed_at: null, runs: [{
    run_id: "a".repeat(32), started_at: "2026-11-14T12:00:00+00:00", finished_at: null,
    status: "completed", mode: "shadow", requests_made: 3,
    report: { decisions: 2, would_lower: 1, held: 1, flagged: 1, unresolved_live: 0 },
  }] },
});
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture(send) {
  const nodes = new Map();
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const app = bootOperations({ document: { querySelector: get, createElement: () => new Element() }, fetch: send });
  return { app, get };
}

test("reads status with GET only and renders pending inventory links and stored report", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return response(result()); });
  await flush();
  assert.equal(calls[0][0], "/api/operations");
  assert.equal(calls[0][1].method, "GET");
  assert.equal(calls[0][1].cache, "no-store");
  assert.match(view.get("#operations-sync-status").textContent, /1 pending.*3 awaiting retry.*2 synced/);
  assert.equal(view.get("#operations-pending").children[0].children[0].href, "/operations?resolve=INV-000003");
  assert.match(view.get("#operations-repricer-status").textContent, /Stopped/);
  assert.match(view.get("#operations-runs").children[0].children[2].textContent, /2 decisions.*1 would lower/);
});

test("unavailable is distinct from empty records and provider strings stay text", async () => {
  const payload = result();
  payload.sheet_sync = { available: false, message: "<img onerror=alert(1)>" };
  payload.repricer = { available: false, message: "Stored repricer unavailable" };
  const view = fixture(async () => response(payload));
  await flush();
  assert.equal(view.get("#operations-sync-status").textContent, "<img onerror=alert(1)>");
  assert.equal(view.get("#operations-pending").children.length, 0);
  assert.doesNotMatch(view.get("#operations-repricer-status").textContent, /No recorded runs|Stopped/);
});

test("malformed, HTML and expired-auth responses cannot become empty status", async () => {
  for (const bad of [new Response("<html>sign in</html>"), response({}, 401), response({}),
    response({ ...result(), read_only: false }), response({ ...result(), sheet_sync: { available: true } }),
    response({ ...result(), repricer: { ...result().repricer, runs: [{}] } })]) {
    await assert.rejects(readOperationsResponse(bad), /Unavailable|Signed out/);
  }
  const badId = result(); badId.sheet_sync.pending_ids = ["javascript:alert(1)"];
  await assert.rejects(readOperationsResponse(response(badId)), /Unavailable/);
  const secretError = fixture(async () => response({ error: "SECRET provider error" }, 503));
  await flush();
  assert.doesNotMatch(secretError.get("#operations-status").textContent, /SECRET/);
});

test("failed refresh retains the last snapshot and labels it possibly outdated", async () => {
  let calls = 0;
  const view = fixture(async () => ++calls === 1 ? response(result()) : response({}, 503));
  await flush();
  const previous = view.get("#operations-runs").children[0];
  await view.app.refresh();
  assert.equal(view.get("#operations-runs").children[0], previous);
  assert.match(view.get("#operations-status").textContent, /outdated/);
});

test("late requests cannot replace a newer snapshot", async () => {
  let resolveFirst, calls = 0;
  const view = fixture(async () => ++calls === 1 ? new Promise(resolve => { resolveFirst = resolve; }) : response(result()));
  await view.app.refresh();
  const newer = view.get("#operations-runs").children[0];
  resolveFirst(response({ ...result(), repricer: { available: false, message: "Older" } }));
  await flush();
  assert.equal(view.get("#operations-runs").children[0], newer);
  assert.doesNotMatch(view.get("#operations-repricer-status").textContent, /Older/);
});

function previewFixture(send, refresh = async () => {}) {
  const nodes = new Map();
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const app = bootRepricerPreview({ document: { querySelector: get }, fetch: send, refresh });
  return { app, get };
}
const previewConfig = () => ({ enabled: true, scope: "isolated_test", mode: "shadow", csrf_token: "a".repeat(43) });
const previewResult = () => ({ scope: "isolated_test", mode: "shadow", prices_changed: false,
  summary: { decisions: 2, would_lower: 1, held: 1, flagged: 1, market_errors: 0, payout_errors: 0, requests_made: 3 } });

test("preview stays disabled until an explicit isolated configuration and operator click", async () => {
  const calls = []; let refreshed = 0;
  const view = previewFixture(async (...args) => { calls.push(args); return response(calls.length === 1 ? previewConfig() : previewResult()); }, async () => { refreshed++; });
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].method, "GET");
  assert.equal(view.get("#repricer-preview-controls").hidden, false);
  assert.equal(view.get("#repricer-preview-start").disabled, false);
  await view.app.preview();
  assert.equal(calls[1][1].method, "POST");
  assert.deepEqual(JSON.parse(calls[1][1].body), { scope: "isolated_test" });
  assert.equal(calls[1][1].headers["X-CSRF-Token"], "a".repeat(43));
  assert.equal(refreshed, 1);
  assert.match(view.get("#repricer-preview-status").textContent, /2 decisions.*1 would lower.*no prices changed/);
});

test("disabled and malformed configurations never expose the preview button", async () => {
  for (const config of [{ enabled: false }, { ...previewConfig(), scope: "production" }, { ...previewConfig(), mode: "live" }]) {
    let calls = 0;
    const view = previewFixture(async () => { calls++; return response(config); });
    await flush();
    await view.app.preview();
    assert.equal(calls, 1);
    assert.equal(view.get("#repricer-preview-controls").hidden, true);
    assert.equal(view.get("#repricer-preview-start").disabled, true);
  }
});

test("preview errors stay generic, do not retry, and reject price-write replies", async () => {
  for (const reply of [response({ error: "SECRET provider <script>" }, 503),
    new Response("<html>SECRET</html>"), response({}, 401),
    response({ ...previewResult(), prices_changed: true }),
    response({ ...previewResult(), summary: { ...previewResult().summary, held: -1 } })]) {
    let calls = 0;
    const view = previewFixture(async () => ++calls === 1 ? response(previewConfig()) : reply);
    await flush();
    await view.app.preview();
    assert.equal(calls, 2);
    assert.doesNotMatch(view.get("#repricer-preview-status").textContent, /SECRET|No prices changed/);
  }
});

test("pending preview blocks repeat clicks without an automatic retry", async () => {
  let calls = 0, resolvePreview;
  const view = previewFixture(async () => ++calls === 1 ? response(previewConfig()) : new Promise(resolve => { resolvePreview = resolve; }));
  await flush();
  const pending = view.app.preview();
  await view.app.preview();
  assert.equal(calls, 2);
  assert.equal(view.get("#repricer-preview-start").disabled, true);
  resolvePreview(response(previewResult()));
  await pending;
  assert.equal(view.get("#repricer-preview-start").disabled, false);
});
