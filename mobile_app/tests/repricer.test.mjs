import test from "node:test";
import assert from "node:assert/strict";
import { bootRepricer, readRepricerResponse, validateReport } from "../static/repricer.mjs";

class Element {
  constructor() { this.children = []; this.handlers = new Map(); this.textContent = ""; }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const response = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const flush = () => new Promise(resolve => setImmediate(resolve));
const runId = "a".repeat(32);
const config = () => ({ enabled: true, controls_enabled: true, scope: "isolated_test", mode: "shadow", csrf_token: "x".repeat(43) });
const run = () => ({ run_id: runId, status: "completed", mode: "shadow", started_at: "2026-11-15T12:00:00+00:00", finished_at: null, requests_made: 3 });
const status = () => ({ scope: "isolated_test", read_only: true, controls_enabled: true, enabled: true, switch_available: true,
  scheduler_running: false, requests_today: 3, daily_request_cap: 5000, requests_utc_day: "2026-11-15", runs: [run()] });
const report = () => ({ scope: "isolated_test", read_only: true, run: run(), total_decisions: 1, next_after: null, decisions: [{
  decision_id: "b".repeat(32), inventory_id: "INV-000001", listing_id: "LISTING-A", action: "hold", reason: "below_floor", flagged: true,
  current_ask: "100.00", beat_us: null, lowest_ask: null, highest_bid: null, my_lowest_ask: "100.00", floor: "101.01", total_cost: "101.01", min_ask: null,
  target: null, proposed: null, stockx_payout: null, formula_payout: null, proposed_payout: null,
  inventory_type: "STANDARD", floor_kind: "cost", payout_check: null, live_status: null, live_operation_id: null, live_checked_at: null,
}] });
function fixture(send, storage = null, search = "") {
  const nodes = new Map(), get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const app = bootRepricer({ document: { querySelector: get, createElement: () => new Element() }, fetch: send,
    crypto: { randomUUID: () => "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" }, storage, search });
  return { app, get };
}
function reads(url) { return response(url.endsWith("config") ? config() : url.endsWith("status") ? status() : report()); }

test("an Activity run link opens its exact saved report using only GET", async () => {
  const calls = [];
  const view = fixture(async (url, options) => { calls.push([url, options.method]); return reads(url); }, null, `?run=${runId}`);
  await flush();
  assert.deepEqual(calls.at(-1), [`/api/operations/repricer/report/${runId}`, "GET"]);
  assert.equal(view.get("#repricer-decisions").children.length, 1);
  assert.ok(calls.every(([, method]) => method === "GET"));
});

test("business saved reports show the live ledger without offering any control", async () => {
  const calls = [];
  const businessConfig = { enabled: true, scope: "business_readonly", mode: "saved_reports", controls_enabled: false };
  const businessStatus = { ...status(), scope: "business_readonly", controls_enabled: false,
    scheduler_running: null, runs: [{ ...run(), mode: "live" }] };
  const businessReport = { ...report(), scope: "business_readonly", run: { ...run(), mode: "live" }, live_summary: {
    suggested_decreases: 2, confirmed: 1, held: 0, failed: 0, prepared: 0, submitted: 1,
    uncertain: 0, not_attempted: 0, unknown: 0, needs_review: true,
  } };
  const view = fixture(async (...args) => {
    calls.push(args);
    return response(args[0].endsWith("config") ? businessConfig : args[0].endsWith("status") ? businessStatus : businessReport);
  });
  await flush();
  assert.equal(view.get("#repricer-controls").hidden, true);
  assert.match(view.get("#repricer-status").textContent, /Switch: on · 3\/5000 StockX requests today/);
  await view.app.report(runId);
  assert.match(view.get("#repricer-report-status").textContent, /1 verified changes.*1 unresolved.*Check the run log before retrying.*cannot change prices/);
  await view.app.act("run"); await view.app.act("stop");
  assert.ok(calls.every(([, options]) => options.method === "GET"));
  assert.equal(view.get("#repricer-run").disabled, true);
});

test("configuration and saved reports use GET only; detailed money and absent values stay exact", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return reads(args[0]); });
  await flush();
  assert.equal(view.get("#repricer-controls").hidden, false);
  assert.equal(view.get("#repricer-run").disabled, false);
  await view.app.report(runId);
  assert.ok(calls.every(([, options]) => options.method === "GET" && options.cache === "no-store"));
  assert.match(view.get("#repricer-status").textContent, /No scheduler running/);
  const item = view.get("#repricer-decisions").children[0];
  assert.match(item.children[0].textContent, /INV-000001.*LISTING-A/);
  assert.match(item.children[1].textContent, /Needs review.*Current CAD 100.00; proposed Unavailable/);
  assert.ok(item.children[2].children.some(node => node.textContent.includes("total cost: CAD 101.01")));
});

test("disabled, reports-only, and invalid config never enable mutations", async () => {
  for (const setting of [{ enabled: false }, { ...config(), controls_enabled: false }, { ...config(), mode: "live" }, { ...config(), scope: "production" }]) {
    const calls = [];
    const view = fixture(async (...args) => { calls.push(args); return response(args[0].endsWith("config") ? setting : status()); });
    await flush();
    await view.app.act("run");
    assert.ok(calls.every(([, options]) => options.method === "GET"));
    assert.equal(view.get("#repricer-controls").hidden, true);
    assert.equal(view.get("#repricer-run").disabled, true);
  }
});

test("manual test run posts exact scope and request ID only after operator action", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return reads(args[0]); });
  await flush();
  assert.equal(calls.length, 2);
  await view.app.act("run");
  const [, options] = calls.find(([, options]) => options.method === "POST");
  assert.deepEqual(JSON.parse(options.body), { scope: "isolated_test", request_id: runId });
  assert.equal(options.headers["X-CSRF-Token"], "x".repeat(43));
  assert.match(view.get("#repricer-action-status").textContent, /completed\. Nothing changed/);
});

test("Ghost is explicit and a lost reply retries its own saved identity", async () => {
  const calls = [], saved = new Map(); let failed = false;
  const storage = { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) };
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    if (url.endsWith("/ghost") && !failed) { failed = true; throw new Error("Lost reply"); }
    return reads(url);
  }, storage);
  await flush();
  assert.ok(calls.every(([, options]) => options.method === "GET"));
  await view.app.act("ghost");
  assert.equal(saved.get("inventoryiq-ghost-repricer-request"), runId);
  assert.match(view.get("#repricer-ghost").textContent, /Retry saved Ghost/);
  await view.app.act("ghost");
  const posts = calls.filter(([, options]) => options.method === "POST");
  assert.equal(posts.length, 2);
  assert.ok(posts.every(([url]) => url.endsWith("/ghost")));
  assert.equal(posts[0][1].body, posts[1][1].body);
  assert.equal(saved.size, 0);
  assert.match(view.get("#repricer-action-status").textContent, /Ghost completed\. Nothing changed/);
});

test("lost response keeps stable request identity through retry and storage recovery", async () => {
  const saved = new Map(), storage = { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) };
  const posts = []; let fail = true;
  const view = fixture(async (url, options) => {
    if (options.method === "POST") { posts.push(JSON.parse(options.body)); if (fail) return response({ error: "SECRET provider error" }, 503); }
    return reads(url);
  }, storage);
  await flush();
  await view.app.act("run");
  assert.equal(saved.size, 1);
  assert.doesNotMatch(view.get("#repricer-action-status").textContent, /SECRET/);
  assert.equal(view.get("#repricer-run").textContent, "Retry saved test request");
  const reloaded = fixture(async (url, options) => { if (options.method === "POST") posts.push(JSON.parse(options.body)); return reads(url); }, storage);
  await flush();
  await reloaded.app.act("run");
  assert.equal(posts[0].request_id, posts[1].request_id);
  assert.equal(saved.size, 0);
});

test("start and stop never imply a scheduler or prices changed", async () => {
  const calls = [];
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    return options.method === "POST" ? response({ scope: "isolated_test", enabled: url.endsWith("start"), scheduler_running: false }) : reads(url);
  });
  await flush();
  await view.app.act("start");
  assert.match(view.get("#repricer-action-status").textContent, /^Enabled\.$/);
  await view.app.act("stop");
  assert.match(view.get("#repricer-action-status").textContent, /stopped/);
  assert.ok(calls.filter(([, options]) => options.method === "POST").every(([, options]) => JSON.parse(options.body).scope === "isolated_test"));
});

test("report pagination appends and late report responses cannot replace selected run", async () => {
  let resolveOld;
  const view = fixture(async url => {
    if (url.includes("/report/" + "c".repeat(32))) return new Promise(resolve => { resolveOld = resolve; });
    return reads(url);
  });
  await flush();
  const old = view.app.report("c".repeat(32));
  await view.app.report(runId);
  const selected = view.get("#repricer-decisions").children[0];
  resolveOld(response({ ...report(), run: { ...run(), run_id: "c".repeat(32) } }));
  await old;
  assert.equal(view.get("#repricer-decisions").children[0], selected);
  await view.app.report(runId, "b".repeat(32));
  assert.equal(view.get("#repricer-decisions").children.length, 2);
});

test("unsafe HTML is text and malformed money, scope, report and auth fail closed", async () => {
  const value = report(); value.decisions[0].listing_id = "<img onerror=alert(1)>";
  const view = fixture(async url => url.includes("/report/") ? response(value) : reads(url));
  await flush(); await view.app.report(runId);
  assert.match(view.get("#repricer-decisions").children[0].children[0].textContent, /<img onerror/);
  for (const bad of [{ ...report(), scope: "production" }, { ...report(), read_only: false },
    { ...report(), decisions: [{ ...report().decisions[0], total_cost: 0 }] },
    { ...report(), next_after: "../bad" }]) assert.throws(() => validateReport(bad), /Couldn't load/);
  const live = { ...report(), scope: "business_readonly", run: { ...run(), mode: "live" } };
  assert.throws(() => validateReport(live), /Couldn't load/);
  await assert.rejects(readRepricerResponse(response({}, 401)), /Signed out/);
  await assert.rejects(readRepricerResponse(new Response("<html>SECRET</html>")), /Couldn't load|Unavailable/);
});

test("pending mutations suppress repeat clicks and never auto retry", async () => {
  let resolveRun, posts = 0;
  const view = fixture(async (url, options) => options.method === "POST" ? (posts++, new Promise(resolve => { resolveRun = resolve; })) : reads(url));
  await flush();
  const pending = view.app.act("run");
  await view.app.act("run"); await view.app.act("stop");
  assert.equal(posts, 1); assert.equal(view.get("#repricer-run").disabled, true);
  resolveRun(response(report())); await pending;
  assert.equal(view.get("#repricer-run").disabled, false);
});
