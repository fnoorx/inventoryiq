import test from "node:test";
import assert from "node:assert/strict";
import { bootReceipt, receiptSummary } from "../static/receipt.mjs";

class Element {
  constructor() {
    this.value = ""; this.textContent = ""; this.hidden = true; this.disabled = false;
    this.handlers = new Map(); this.children = []; this.classList = { toggle() {} };
  }
  addEventListener(name, callback) { this.handlers.set(name, [...(this.handlers.get(name) || []), callback]); }
  async emit(name) { for (const handler of this.handlers.get(name) || []) await handler({ preventDefault() {} }); }
  dispatchEvent(event) { this.dispatched = [...(this.dispatched || []), event.type]; }
  replaceChildren(...children) { this.children = children; }
  append(child) { this.children.push(child); }
  set innerHTML(value) { throw new Error(`Unsafe markup: ${value}`); }
}

const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const proposal = {
  retailer: "S1", purchase_date: "2026-11-14", receipt_reference: "R-123", currency: "CAD",
  subtotal: "100.00", tax: null, shipping: null, discount: null, total: "113.00",
  lines: [{ description: "Shoe <script>", style_code: "ABC-123", size: "9W", quantity: 1, printed_line_total: "100.00" }],
  warnings: [], requires_review: true,
};

function fixture(send) {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const inputs = new Map();
  get("#purchase-form").elements = { namedItem: name => {
    if (!inputs.has(name)) inputs.set(name, new Element()); return inputs.get(name);
  } };
  const document = { querySelector: get, createElement: () => new Element() };
  const app = bootReceipt({ document, fetch: send });
  return { get, field: name => get("#purchase-form").elements.namedItem(name), app };
}

test("disabled receipt preview never offers upload", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return reply({ available: false }); });
  await view.app.ready;
  assert.equal(view.get("#receipt-form").hidden, true);
  assert.equal(calls.length, 1);
});

test("photo remains transient; proposal text is shown but no pair cost is copied", async () => {
  const calls = [];
  const view = fixture(async (url, options) => {
    calls.push([url, options]);
    return url.endsWith("/config") ? reply({ available: true }) : reply({ proposal });
  });
  await view.app.ready;
  assert.equal(view.get("#receipt-form").hidden, false);
  const photo = view.get("#receipt-photo");
  const file = new Blob(["synthetic-photo"], { type: "image/png" });
  photo.files = [file];
  await view.get("#receipt-form").emit("submit");
  assert.equal(calls[1][1].body, file);
  assert.equal(photo.value, "");
  assert.equal(view.get("#receipt-result").hidden, false);
  assert.ok(view.get("#receipt-summary").children.some(row => row.textContent.includes("Shoe <script>")));
  assert.equal(view.field("total_cost").value, "");
  assert.equal(view.field("purchase_date").value, "");
  assert.equal(view.field("receipt_reference").value, "");
  assert.equal(view.field("total_cost").value, "");
});

test("invalid photo and invalid reply do not create a proposal", async () => {
  let calls = 0;
  const view = fixture(async url => { calls++; return url.endsWith("/config") ? reply({ available: true }) : reply({ proposal: { lines: [] } }); });
  await view.app.ready;
  view.get("#receipt-photo").files = [new Blob(["x"], { type: "text/plain" })];
  await view.get("#receipt-form").emit("submit");
  assert.equal(calls, 1);
  view.get("#receipt-photo").files = [new Blob(["x"], { type: "image/png" })];
  await view.get("#receipt-form").emit("submit");
  assert.equal(view.get("#receipt-result").hidden, true);
  assert.match(view.get("#receipt-status").textContent, /Couldn't read the receipt/);
});

test("summary keeps missing amounts visibly unreadable", () => {
  assert.match(receiptSummary(proposal)[0], /Store: S1/);
  assert.ok(receiptSummary(proposal).some(row => row.includes("Tax: unreadable")));
});
