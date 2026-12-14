import test from "node:test";
import assert from "node:assert/strict";
import { bootInventory, needsAcknowledgement, sheetNote } from "../static/inventory.mjs";
import { applyScannerLabels, bootScannerMode, intakeText } from "../static/intake-mode.mjs";

class Element {
  constructor() { this.handlers = new Map(); this.children = []; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.classList = { toggle() {} }; }
  addEventListener(name, callback) { this.handlers.set(name, [...(this.handlers.get(name) || []), callback]); }
  async emit(name, event = {}) { for (const callback of this.handlers.get(name) || []) await callback({ target: this, preventDefault() {}, ...event }); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  focus() {}
}
function memoryStorage() {
  const data = new Map();
  return { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) };
}
const fields = { product_name: "Test shoe", style_code: "TEST-001", size: "10", size_system: "", item_type: "Footwear", purchased_from: "S1", source_custom: "", tax_choice: "13", purchase_date: "2026-11-16", quantity: "1", price_paid: "100.00", total_cost: "113.00", gtin: "", receipt_reference: "" };
const response = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const flush = () => new Promise(resolve => setImmediate(resolve));

function businessFixture({ evidence = [], duplicates = [], sheet = [{ inventory_id: "INV-000101", sheet_sync_status: "synced" }] } = {}) {
  const nodes = new Map(), inputs = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const form = get("#purchase-form");
  form.elements = { namedItem: name => { if (!inputs.has(name)) { const element = new Element(); element.name = name; inputs.set(name, element); } return inputs.get(name); } };
  for (const [name, value] of Object.entries(fields)) form.elements.namedItem(name).value = value;
  const document = { querySelector: get, createElement: () => new Element() };
  const calls = [];
  const send = async (url, options) => {
    calls.push({ url, headers: options.headers, body: options.body && JSON.parse(options.body) });
    if (url === "/api/inventory") return response({ units: [], mode: "business", currency: "CAD", purchase_sources: ["S1"], csrf_token: "session-token" });
    if (url.endsWith("/review")) return response({ purchase: JSON.parse(options.body), review_token: "signed", possible_duplicates: duplicates, existing_ids: [], sheet_evidence: evidence, batch_price_paid: "100.00", batch_total_cost: "113.00", mode: "business", csrf_token: "session-token" });
    if (url.endsWith("/confirm")) return response({ inventory_ids: ["INV-000101"], created: true, mode: "business", sheet }, 201);
    throw new Error("Unexpected endpoint");
  };
  bootInventory({ document, window: new Element(), storage: memoryStorage(), sessionStorage: memoryStorage(), fetch: send, uuid: () => "22222222-2222-4222-8222-222222222222" });
  return { get, form, calls };
}

test("business purchase saves in one tap and reports the Sheet update", async () => {
  const app = businessFixture();
  await flush(); await flush();
  assert.equal(app.get("#intake-intro").textContent, "");
  assert.doesNotMatch(app.get("#intake-intro").textContent, /test inventory/i);
  await app.form.emit("submit");
  assert.equal(app.get("#confirm-purchase").textContent, "Save extra pairs");
  assert.equal(app.get("#confirm-note").textContent, "Saves to inventory and the Google Sheet.");
  assert.equal(app.get("#purchase-review").hidden, true);
  const confirm = app.calls.find(call => call.url.endsWith("/confirm"));
  assert.equal(confirm.headers["X-CSRF-Token"], "session-token");
  assert.match(app.get("#intake-status").textContent, /INV-000101.*Added to the Sheet/);
});

test("Sheet-only evidence must be acknowledged before a business confirm", async () => {
  const app = businessFixture({ evidence: ["ITEMS ON HOLD row 7 (style only; this tab has no size column): TEST-001 hold"] });
  await flush(); await flush();
  await app.form.emit("submit");
  assert.equal(app.get("#sheet-evidence").hidden, false);
  assert.equal(app.get("#sheet-evidence").children[0].textContent, "ITEMS ON HOLD row 7 (style only; this tab has no size column): TEST-001 hold");
  assert.equal(app.get("#duplicate-label").hidden, false);
  await app.get("#confirm-purchase").emit("click");
  assert.equal(app.calls.filter(call => call.url.endsWith("/confirm")).length, 0);
  app.get("#duplicate-ack").checked = true;
  await app.get("#confirm-purchase").emit("click");
  assert.equal(app.calls.find(call => call.url.endsWith("/confirm")).body.acknowledge_duplicates, true);
});

test("a pending Sheet mirror is reported with the retry path, not as a failure to save", async () => {
  const app = businessFixture({ sheet: [{ inventory_id: "INV-000101", sheet_sync_status: "retry_pending" }] });
  await flush(); await flush();
  await app.form.emit("submit");
  await app.get("#confirm-purchase").emit("click");
  assert.match(app.get("#intake-status").textContent, /Saved: INV-000101.*Sheet not updated for INV-000101.*retry in Operations/);
});

test("acknowledgement and Sheet notes are pure and use concise purchase labels", () => {
  assert.equal(needsAcknowledgement({ existing_ids: [], possible_duplicates: [] }), false);
  assert.equal(needsAcknowledgement({ existing_ids: [], possible_duplicates: [], sheet_evidence: ["x"] }), true);
  assert.equal(needsAcknowledgement({ existing_ids: ["INV-000001"], possible_duplicates: ["INV-000001"], sheet_evidence: ["x"] }), false);
  assert.equal(sheetNote({ mode: "local_test" }), "");
  assert.match(sheetNote({ mode: "business", sheet: null }), /unknown/);
  assert.equal(intakeText("local_test").confirmButton, "Save extra pairs");
  assert.equal(intakeText("anything").confirmNote, "Saves to test inventory.");
  for (const value of Object.values(intakeText("business"))) assert.doesNotMatch(value, /test inventory/i);
});

test("scanner shows inventory labels when the server offers business intake; failures keep defaults", async () => {
  const nodes = new Map();
  const document = { querySelector: selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); } };
  assert.equal(await bootScannerMode({ document, fetch: async () => response({ enabled: false, mode: "local_test" }) }), null);
  assert.equal(await bootScannerMode({ document, fetch: async () => response({ error: "disabled" }, 403) }), null);
  assert.equal(await bootScannerMode({ document, fetch: async () => { throw new Error("offline"); } }), null);
  assert.equal(await bootScannerMode({ document, fetch: async () => response({ enabled: true, mode: "business" }) }), "business");
  assert.equal(document.querySelector("#scan-footer-note").textContent, "");
  applyScannerLabels(document, "local_test");
});

test("live intake hides the receipt reference field and never sends a hidden value", async () => {
  const app = businessFixture();
  app.form.elements.namedItem("receipt_reference").value = "R-1";
  await flush(); await flush();
  assert.equal(app.get("#receipt-reference-label").hidden, true);
  assert.equal(app.form.elements.namedItem("receipt_reference").value, "");
  await app.form.emit("submit");
  const review = app.calls.find(call => call.url.endsWith("/review"));
  assert.equal(review.body.receipt_reference, "");
});
