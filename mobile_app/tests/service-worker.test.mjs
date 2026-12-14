import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";

const source = await readFile(new URL("../static/service-worker.js", import.meta.url), "utf8");

function worker(windows = []) {
  const handlers = {}, calls = [];
  const self = {
    location: { origin: "https://inventory.example.test" },
    addEventListener: (name, callback) => { handlers[name] = callback; },
    registration: { showNotification: async (...args) => { calls.push(["show", ...args]); } },
    clients: {
      matchAll: async () => windows,
      openWindow: async (url) => { calls.push(["open", url]); },
    },
  };
  vm.runInNewContext(source, { self, URL });
  return { handlers, calls };
}

test("push ignores supplied secret text and URLs and never installs a cache handler", async () => {
  const { handlers, calls } = worker();
  assert.deepEqual(Object.keys(handlers), ["push", "notificationclick"]);
  let pending;
  handlers.push({ data: { json() { throw new Error("Untrusted payload was read"); } },
    waitUntil: (promise) => { pending = promise; } });
  await pending;
  assert.equal(calls[0][1], "InventoryIQ");
  assert.equal(calls[0][2].body, "You have a new update. Open Activity to review.");
  assert.equal(calls[0][2].tag, undefined);
  assert.equal(calls[0][2].data.url, "/activity");
});

test("notification click opens only the fixed authenticated Activity route", async () => {
  const { handlers, calls } = worker([{ url: "https://evil.test/", navigate() { assert.fail(); } }]);
  let pending, closed = false;
  handlers.notificationclick({ notification: { data: { url: "https://evil.test/" },
    close() { closed = true; } }, waitUntil: (promise) => { pending = promise; } });
  await pending;
  assert.equal(closed, true);
  assert.deepEqual(calls, [["open", "https://inventory.example.test/activity"]]);
});

test("notification click focuses an existing same-origin app after navigating", async () => {
  const navigations = [];
  const { handlers, calls } = worker([{ url: "https://inventory.example.test/stock",
    async navigate(url) { navigations.push(url); return { async focus() { navigations.push("focus"); } }; } }]);
  let pending;
  handlers.notificationclick({ notification: { close() {} }, waitUntil: (promise) => { pending = promise; } });
  await pending;
  assert.deepEqual(navigations, ["https://inventory.example.test/activity", "focus"]);
  assert.deepEqual(calls, []);
});

test("business categories choose fixed wording, quiet delivery and safe routes", async () => {
  for (const [code, silent, route] of [["sale", false, "/activity"], ["sync", false, "/operations"],
    ["repricer", false, "/repricer"], ["scan", true, "/research"], ["digest", true, "/activity"]]) {
    const { handlers, calls } = worker();
    let pending;
    handlers.push({ data: { json: () => ({ version: 1, code, event_id: 42,
      title: "PRIVATE", body: "PRIVATE", url: "https://evil.test", silent: !silent }) },
      waitUntil: promise => { pending = promise; } });
    await pending;
    const options = calls[0][2];
    assert.equal(options.silent, silent);
    assert.equal(options.renotify, false);
    assert.equal(JSON.stringify(calls).includes("PRIVATE"), false);
    assert.equal(options.tag, `inventoryiq-${code}-42`);
    handlers.notificationclick({ notification: { data: options.data, close() {} },
      waitUntil: promise => { pending = promise; } });
    await pending;
    assert.deepEqual(calls[1], ["open", "https://inventory.example.test/activity?event=42"]);
    handlers.notificationclick({ notification: { data: { code, url: "https://evil.test" }, close() {} },
      waitUntil: promise => { pending = promise; } });
    await pending;
    assert.deepEqual(calls[2], ["open", `https://inventory.example.test${route}`]);
  }
});

test("malformed category metadata falls back to the generic visible alert", async () => {
  for (const value of [null, {}, {version: 1, code: "__proto__", event_id: 3},
    {version: 1, code: "sale", event_id: "42"}]) {
    const { handlers, calls } = worker();
    let pending;
    handlers.push({ data: { json: () => value }, waitUntil: promise => { pending = promise; } });
    await pending;
    assert.equal(calls[0][1], "InventoryIQ");
    assert.equal(calls[0][2].tag, undefined);
  }
});
