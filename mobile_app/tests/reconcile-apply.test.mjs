import test from "node:test";
import assert from "node:assert/strict";
import { bootReconcileApply } from "../static/reconcile-apply.mjs";

const ID = "1234567812344abc8abc123456789abc";
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
class Element {
  constructor() { this.children = []; this.handlers = new Map(); this.textContent = ""; this.value = ""; }
  replaceChildren(...items) { this.children = items; }
  append(...items) { this.children.push(...items); }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  set innerHTML(value) { throw Error(`unsafe ${value}`); }
}
function fixture(send, existing = "") {
  const nodes = new Map(), memory = new Map([["inventoryiq-test-reconcile-request", existing]]);
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const storage = { getItem: key => memory.get(key), setItem: (key, value) => memory.set(key, value) };
  const app = bootReconcileApply({ document: { querySelector: get, createElement: () => new Element() },
    fetch: send, storage, crypto: { randomUUID: () => "12345678-1234-4abc-8abc-123456789abc" } });
  return { app, get, memory };
}
const config = { enabled: true, scope: "isolated_test", csrf_token: "secret" };
const review = { scope: "isolated_test", eligible: true, issue_counts: { blocked: 0 }, review_token: "reviewed",
  changes: [{ inventory_id: "INV-000001", field: "product_name", old_value: "Before", new_value: "<img src=x>" }] };

test("explicit review shows text, confirmation saves request and requires CSRF", async () => {
  const calls = [];
  const view = fixture(async (path, options) => {
    calls.push([path, options]);
    if (path.endsWith("config")) return reply(config);
    if (path.endsWith("review")) return reply(review);
    return reply({ request_id: ID, status: "succeeded", second_preview_noop: true });
  });
  assert.equal(calls.length, 0);
  await view.app.reviewCurrent();
  assert.equal(view.get("#apply-confirm").disabled, false);
  assert.match(view.get("#apply-changes").children[0].children[1].textContent, /<img src=x>/);
  await view.app.confirmReview();
  assert.equal(view.memory.get("inventoryiq-test-reconcile-request"), ID);
  assert.equal(calls[2][1].headers["X-CSRF-Token"], "secret");
  assert.equal(JSON.parse(calls[2][1].body).request_id, ID);
  assert.match(view.get("#apply-status").textContent, /Nothing left to change/);
  assert.equal(view.get("#apply-confirm").disabled, true);
});

test("lost confirmation response recovers by UUID without retrying write", async () => {
  const calls = [];
  const view = fixture(async path => {
    calls.push(path);
    if (path.endsWith("config")) return reply(config);
    if (path.endsWith("review")) return reply(review);
    if (path.endsWith("confirm")) throw Error("private");
    return reply({ request_id: ID, status: "succeeded" });
  });
  await view.app.reviewCurrent();
  await view.app.confirmReview();
  assert.match(view.get("#apply-status").textContent, /Result unclear/);
  await view.app.recoverStatus();
  assert.match(view.get("#apply-status").textContent, /^Applied\. Nothing left to change\.$/);
  assert.equal(calls.filter(x => x.endsWith("confirm")).length, 1);
});

test("ineligible or unsafe reviews cannot be confirmed", async () => {
  for (const candidate of [{ ...review, eligible: false }, { ...review, issue_counts: { blocked: 1 } },
    { ...review, changes: [{ ...review.changes[0], new_value: "Unavailable" }] }]) {
    const view = fixture(async path => reply(path.endsWith("config") ? config : candidate));
    await view.app.reviewCurrent();
    assert.equal(view.get("#apply-confirm").disabled, true);
  }
});
