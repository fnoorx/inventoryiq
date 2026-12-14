import test from "node:test";
import assert from "node:assert/strict";
import { bootFeedTrigger, checkScan, describeLast, describeScan } from "../static/feed-trigger.mjs";

class Element {
  constructor() { this.textContent = ""; this.listeners = {}; this.hidden = false; this.disabled = false; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
}
const ID = "0123456789abcdef0123456789abcdef";
const reply = (data, status = 200) => new Response(JSON.stringify(data), {status, headers: {"Content-Type": "application/json"}});
const scan = (status, extra = {}) => ({request_id: ID, status, reason: null, progress: null, summary: null, ...extra});
const summary = {products: 261, new: 3, price_changes: 8, finished_at: "2026-11-16T12:00:00+00:00"};

function fixture() {
  const nodes = Object.fromEntries(["feed-scan-box", "feed-scan-run", "feed-scan-retry", "feed-scan-status", "feed-scan-last"].map(id => [`#${id}`, new Element()]));
  return {nodes, document: {querySelector: selector => nodes[selector]}};
}
const settle = () => new Promise(setImmediate);

test("state text covers starting, scanning, offline, failed, completed and review", () => {
  assert.equal(describeScan(null).text, "");
  assert.deepEqual(describeScan(scan("pending")), {text: "Starting…", busy: true, retry: false});
  assert.equal(describeScan(scan("started")).text, "Scanning…");
  assert.equal(describeScan(scan("started", {progress: {pages: 3, products: 60}})).text, "Scanning… 60 found");
  assert.equal(describeScan(scan("started", {progress: {pages: 3, products: 12, total: null}})).text, "Scanning… 12 found");
  assert.equal(describeScan(scan("started", {progress: {pages: 3, products: 12, total: 40}})).text, "Scanning… 12 of 40");
  assert.equal(describeScan(scan("started", {progress: {pages: 3, products: 12, total: 40}})).busy, true);
  assert.deepEqual(describeScan(scan("not_started", {reason: "no_acknowledgement"})), {text: "PC is offline.", busy: false, retry: true});
  assert.match(describeScan(scan("failed")).text, /Last results kept/);
  assert.equal(describeScan(scan("failed")).retry, true);
  assert.match(describeScan(scan("completed", {summary})).text, /261 products · 3 new · 8 price changes/);
  assert.match(describeScan(scan("needs_review")).text, /Needs review/);
  assert.equal(describeLast(null), "");
  assert.match(describeLast({products: 1, new: 0, price_changes: 0}), /1 products/);
});

test("server data is validated before display", () => {
  assert.equal(checkScan(null), null);
  for (const bad of [{}, scan("running"), {...scan("started"), request_id: "x"}, scan("completed"),
    scan("started", {progress: {pages: -1, products: 1}}), scan("completed", {summary: {...summary, new: "3"}}),
    scan("started", {progress: {pages: 1, products: 50, total: 40}}), scan("started", {progress: {pages: 1, products: 5, total: "9"}})])
    assert.throws(() => checkScan(bad));
});

test("a missing bridge shows a disabled Run scan with a PC connection explanation", async () => {
  const f = fixture();
  bootFeedTrigger({document: f.document, send: async () => new Response("Not found", {status:404})});
  await settle();
  assert.equal(f.nodes["#feed-scan-box"].hidden, false);
  assert.equal(f.nodes["#feed-scan-run"].disabled, true);
  assert.match(f.nodes["#feed-scan-status"].textContent, /Windows FEED worker/);
});

test("control stays hidden when capability is unknown or explicitly disabled", async () => {
  for (const send of [async () => reply({enabled: false, scan: null}), async () => { throw new Error("offline"); }]) {
    const f = fixture();
    bootFeedTrigger({document: f.document, send});
    await settle();
    assert.equal(f.nodes["#feed-scan-box"].hidden, true);
  }
});

test("shows previous completed result at load and loads saved results", async () => {
  const f = fixture(); let completed = 0;
  bootFeedTrigger({document: f.document, onCompleted: () => completed++,
    send: async () => reply({enabled: true, scan: scan("completed", {summary}), last_completed: {request_id: ID, ...summary}})});
  await settle();
  assert.equal(f.nodes["#feed-scan-box"].hidden, false);
  assert.match(f.nodes["#feed-scan-last"].textContent, /Last scan: 261 products/);
  assert.equal(completed, 1);
});

test("start, progress and completion; previous results are never cleared by the control", async () => {
  const f = fixture(), calls = [], timers = []; let completed = 0, polls = 0;
  bootFeedTrigger({document: f.document, newId: () => ID, delay: fn => timers.push(fn), onCompleted: () => completed++,
    send: async (url, options) => {
      calls.push({url, options});
      if (options?.method === "POST") return reply(scan("pending"), 202);
      if (calls.length === 1) return reply({enabled: true, scan: null, last_completed: {request_id: "f".repeat(32), ...summary}});
      polls++;
      return reply({enabled: true, last_completed: null,
        scan: polls === 1 ? scan("started", {progress: {pages: 2, products: 40}}) : scan("completed", {summary})});
    }});
  await settle();
  const completedAtLoad = completed;
  await f.nodes["#feed-scan-run"].listeners.click();
  assert.deepEqual(JSON.parse(calls[1].options.body), {request_id: ID});
  assert.equal(calls[1].options.headers["X-Scan-Request"], "1");
  assert.equal(f.nodes["#feed-scan-status"].textContent, "Starting…");
  assert.equal(f.nodes["#feed-scan-run"].disabled, true);
  timers.shift()(); await settle();
  assert.equal(f.nodes["#feed-scan-status"].textContent, "Scanning… 40 found");
  assert.equal(f.nodes["#feed-scan-last"].textContent, "Last scan: 261 products · 3 new · 8 price changes");  // previous result stays visible while scanning
  timers.shift()(); await settle();
  assert.match(f.nodes["#feed-scan-status"].textContent, /Done: 261 products/);
  assert.equal(completed, completedAtLoad + 1);
  assert.equal(f.nodes["#feed-scan-run"].disabled, false);
});

test("offline PC shows Scan not started with an explicit Retry that sends a new request", async () => {
  const f = fixture(), bodies = [], timers = []; let n = 0;
  const ids = ["a".repeat(32), "b".repeat(32)];
  bootFeedTrigger({document: f.document, newId: () => ids[n++], delay: fn => timers.push(fn),
    send: async (url, options) => {
      if (options?.method === "POST") { bodies.push(JSON.parse(options.body).request_id); return reply({...scan("pending"), request_id: bodies.at(-1)}, 202); }
      if (!bodies.length) return reply({enabled: true, scan: null, last_completed: null});
      return reply({enabled: true, last_completed: null, scan: {...scan("not_started", {reason: "no_acknowledgement"}), request_id: bodies.at(-1)}});
    }});
  await settle();
  await f.nodes["#feed-scan-run"].listeners.click();
  timers.shift()(); await settle();
  assert.equal(f.nodes["#feed-scan-status"].textContent, "PC is offline.");
  assert.equal(f.nodes["#feed-scan-retry"].hidden, false);
  assert.equal(timers.length, 0);                      // no automatic retry or polling
  await f.nodes["#feed-scan-retry"].listeners.click();
  assert.deepEqual(bodies, ids);
});

test("a scan already running elsewhere is adopted from the busy reply", async () => {
  const f = fixture(), timers = [];
  bootFeedTrigger({document: f.document, newId: () => ID, delay: fn => timers.push(fn),
    send: async (url, options) => options?.method === "POST"
      ? reply({error: "A FEED scan is already running.", scan: scan("started")}, 409)
      : reply({enabled: true, scan: null, last_completed: null})});
  await settle();
  await f.nodes["#feed-scan-run"].listeners.click();
  assert.equal(f.nodes["#feed-scan-status"].textContent, "Scanning…");
  assert.equal(timers.length, 1);
});

test("provider text is written with textContent and bad request IDs never post", async () => {
  const f = fixture(); let posts = 0;
  bootFeedTrigger({document: f.document, newId: () => "short",
    send: async (url, options) => { if (options?.method === "POST") posts++; return reply({enabled: true, scan: null, last_completed: null}); }});
  await settle();
  await f.nodes["#feed-scan-run"].listeners.click();
  assert.equal(posts, 0);
  assert.match(f.nodes["#feed-scan-status"].textContent, /Reload the app over HTTPS/);
});
