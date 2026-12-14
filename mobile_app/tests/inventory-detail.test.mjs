import test from "node:test";
import assert from "node:assert/strict";
import { bootInventoryDetail, detailValue, validInventoryId } from "../static/inventory-detail.mjs";

class Element {
  constructor() { this.hidden = false; this.children = []; this.handlers = new Map(); }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
}
const response = body => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
const unit = (patch = {}) => ({ inventory_id: "INV-000001", product_name: "Synthetic shoe", currency: "CAD",
  total_cost: "112.99", price_paid: "99.99", cost_needs_review: false, unavailable_fields: [], ...patch });
const detail = (patch = {}) => ({ unit: unit(), mode: "local_test", read_only: true, ...patch });
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture(send, pathname = "/stock/INV-000001") {
  const nodes = new Map();
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const app = bootInventoryDetail({ document: { querySelector: get, createElement: () => new Element() },
    fetch: send, location: { pathname } });
  return { app, get };
}
const texts = node => [node.textContent || "", ...node.children.flatMap(texts)];

test("detail ID accepts only exact permanent ASCII identities", () => {
  for (const value of ["INV-000001", "INV-1000000"]) assert.equal(validInventoryId(value), true);
  for (const value of [null, "INV-000000", "INV-0000001", "INV-１２３４５６", "inv-000001", "INV-000001%", "INV-" + "1".repeat(101)]) {
    assert.equal(validInventoryId(value), false);
  }
});

test("money stays exact and missing or invalid facts stay explicit", () => {
  assert.equal(detailValue(unit(), "total_cost", "money"), "CAD 112.99");
  assert.equal(detailValue(unit({ payout: "0.00" }), "payout", "money"), "CAD 0.00");
  for (const value of [null, "", "-", "N/A"]) {
    assert.equal(detailValue(unit({ total_cost: value }), "total_cost", "money"), "Not recorded");
  }
  for (const value of [0, "0.00", "NaN", "-1.00", "1e6", "0.1"]) {
    assert.equal(detailValue(unit({ total_cost: value }), "total_cost", "money"), "Needs review");
  }
  assert.equal(detailValue(unit({ unavailable_fields: ["sheet_row"] }), "sheet_row"), "Not available in this database");
  assert.equal(detailValue(unit({ repricer_blocked: false }), "repricer_blocked", "boolean"), "No");
});

test("detail reads exact ID once and renders provider strings only as text", async () => {
  const calls = [];
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    return response(detail({ unit: unit({ product_name: "<img src=x onerror=alert(1)>", stockx_listing_id: "listing-one" }) }));
  });
  await flush();
  assert.equal(calls.length, 1); assert.equal(calls[0][0], "/api/stock/INV-000001");
  assert.equal(calls[0][1].cache, "no-store");
  assert.equal(view.get("#unit-content").hidden, false);
  assert.ok(texts(view.get("#unit-content")).includes("<img src=x onerror=alert(1)>"));
  assert.ok(texts(view.get("#unit-content")).includes("listing-one"));
  assert.match(view.get("#unit-context").textContent, /^Test inventory/);
});

test("business details and missing costs are labelled", async () => {
  const view = fixture(async () => response(detail({ mode: "business_readonly", unit: unit({ total_cost: null, cost_needs_review: true }) })));
  await flush();
  assert.equal(view.get("#unit-context").textContent, "");
  assert.equal(view.get("#unit-status").textContent, "Cost needs review.");
  assert.ok(texts(view.get("#unit-content")).includes("Not recorded"));
});

test("invalid route identity never requests data", async () => {
  let calls = 0;
  const view = fixture(async () => { calls++; return response(detail()); }, "/stock/INV-000001%25");
  await flush();
  assert.equal(calls, 0); assert.match(view.get("#unit-status").textContent, /exact inventory ID/);
});

test("failed auth, unavailable, missing and malformed responses show no details", async () => {
  for (const result of [
    new Response("{}", { status: 401 }), new Response("gateway", { status: 502 }),
    new Response(JSON.stringify({ error: "No inventory unit has this exact ID." }), { status: 404, headers: { "Content-Type": "application/json" } }),
    response({}), response(detail({ unit: unit({ inventory_id: "INV-000002" }) })),
    response(detail({ read_only: false })),
  ]) {
    const view = fixture(async () => result);
    await flush();
    assert.equal(view.get("#unit-content").hidden, true);
    assert.equal(view.get("#unit-content").children.length, 0);
    assert.match(view.get("#unit-status").textContent, /sign-in expired|did not return|exact ID|Invalid inventory details/);
  }
});

test("refresh clears previous facts and stale responses cannot replace the current read", async () => {
  let first, calls = 0;
  const view = fixture(async () => ++calls === 1 ? new Promise(resolve => { first = resolve; })
    : response(detail({ unit: unit({ product_name: "Latest saved value" }) })));
  await view.app.refresh();
  first(response(detail({ unit: unit({ product_name: "Old value" }) })));
  await flush();
  assert.ok(texts(view.get("#unit-content")).includes("Latest saved value"));
  assert.ok(!texts(view.get("#unit-content")).includes("Old value"));
});
