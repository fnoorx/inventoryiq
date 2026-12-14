import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const runner = require("../chrome_extension/runner.js");

const PID = "00000000-0000-4000-8000-000000000101";
const URL_ = "https://stockx.com/synthetic-test-shoe";

function ldScript(value) { return { type: "application/ld+json", textContent: JSON.stringify(value) }; }

// A fake Chrome whose product page hydrates over several checks, as StockX does:
// the server HTML has only BreadcrumbList, then the Product entry appears.
function fakeChrome({ url = URL_, hydrateAfter = 2, sku = PID, queryResult = '{"product_id":"x"}' } = {}) {
  let checks = 0;
  const calls = [];
  globalThis.document = { scripts: [ldScript({ "@type": "BreadcrumbList" })] };
  globalThis.stockxMarketQuery = () => {};
  globalThis.chrome = {
    tabs: {
      create: async () => { calls.push("create"); return { id: 7 }; },
      get: async () => ({ url }),
      remove: async () => { calls.push("remove"); },
    },
    scripting: {
      executeScript: async ({ func, args }) => {
        if (func === runner.pageHasProduct) {
          checks += 1;
          if (checks > hydrateAfter) globalThis.document.scripts = [ldScript({ "@type": "Product", sku }), ldScript({ "@type": "BreadcrumbList" })];
          return [{ result: func(...args) }];
        }
        calls.push("query");
        return [{ result: queryResult }];
      },
    },
  };
  return calls;
}

function job(deadlineMs) {
  return { job_id: "j", url: URL_, product_id: PID, variant_id: "v", deadline_ms: deadlineMs };
}

const instant = { sleep: async () => {} };

test("waits for the hydrated Product with the exact SKU before querying", async () => {
  const calls = fakeChrome({ hydrateAfter: 3 });
  const reply = await runner.readJob(job(Date.now() + 20000), instant);
  assert.deepEqual(reply, { raw: { product_id: "x" }, stage: null });
  assert.deepEqual(calls, ["create", "query", "remove"]);
});

test("BreadcrumbList alone or another SKU never starts the query", async () => {
  let clock = 0;
  const now = () => clock;
  const sleep = async ms => { clock += ms; };
  const calls = fakeChrome({ sku: "another-product", hydrateAfter: 0 });
  const reply = await runner.readJob(job(20000), { now, sleep });
  assert.deepEqual(reply, { raw: null, stage: "load-timeout" });
  assert.deepEqual(calls, ["create", "remove"]);
});

test("a different product path is a redirect, a query string is not", async () => {
  assert.equal(runner.samePage(URL_ + "?size=9", URL_), true);
  assert.equal(runner.samePage("https://stockx.com/other-shoe", URL_), false);
  const calls = fakeChrome({ url: "https://stockx.com/other-shoe" });
  const reply = await runner.readJob(job(Date.now() + 20000), instant);
  assert.deepEqual(reply, { raw: null, stage: "redirect" });
  assert.deepEqual(calls, ["create", "remove"]);
});

test("reports fixed codes for expired jobs and failed or oversized queries", async () => {
  fakeChrome();
  assert.deepEqual(await runner.readJob(job(Date.now() - 1), instant), { raw: null, stage: "expired" });
  assert.deepEqual(await runner.readJob({ ...job(Date.now() + 20000), url: "https://evil.example/x" }, instant), { raw: null, stage: "expired" });
  fakeChrome({ queryResult: null, hydrateAfter: 0 });
  assert.deepEqual(await runner.readJob(job(Date.now() + 20000), instant), { raw: null, stage: "query" });
  fakeChrome({ queryResult: "x".repeat(200001), hydrateAfter: 0 });
  assert.deepEqual(await runner.readJob(job(Date.now() + 20000), instant), { raw: null, stage: "too-large" });
  assert.deepEqual(Object.values(runner.STAGES).sort(),
    ["expired", "identity", "load-timeout", "query", "redirect", "tab", "too-large"]);
});

const RUNNER_URL = "chrome-extension://abcdefghijklmnopabcdefghijklmnop/runner.html";
const RECOVERY_URL = RUNNER_URL + "?recover=1";

function fakeRunnerTabs(tabs, current) {
  const changes = [];
  globalThis.chrome = {
    runtime: { getURL: () => RUNNER_URL },
    tabs: {
      getCurrent: async () => current,
      query: async () => tabs,
      update: async (id, options) => { changes.push([id, options]); },
      remove: async id => { changes.push(["close", id]); },
    },
  };
  return changes;
}

test("automatic recovery keeps one runner and preserves its pin without closing unrelated tabs", async () => {
  const current = { id: 5, url: RECOVERY_URL };
  const changes = fakeRunnerTabs([
    { id: 1, url: RUNNER_URL, discarded: true, pinned: true },
    { id: 2, url: URL_ },
    { id: 3, url: RECOVERY_URL, frozen: true },
    { id: 4, url: RUNNER_URL + "?other=true" },
    current,
  ], current);
  assert.equal(await runner.prepareRunner(RECOVERY_URL), true);
  assert.deepEqual(changes, [[5, { pinned: true }], ["close", 1], ["close", 3]]);
});

test("a late recovery tab yields to the newer recovery tab while a manual open is unchanged", async () => {
  const current = { id: 5, url: RECOVERY_URL };
  const changes = fakeRunnerTabs([current, { id: 6, url: RECOVERY_URL }], current);
  assert.equal(await runner.prepareRunner(RUNNER_URL), true);
  assert.deepEqual(changes, []);
  assert.equal(await runner.prepareRunner(RECOVERY_URL), false);
  assert.deepEqual(changes, [["close", 5]]);
});
