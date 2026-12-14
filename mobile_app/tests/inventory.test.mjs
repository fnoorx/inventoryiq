import test from "node:test";
import assert from "node:assert/strict";
import { loadDraft, saveDraft, styleSizeOptions } from "../static/batch-intake.mjs";
import { bootInventory, purchaseFromFields, readInventoryResponse } from "../static/inventory.mjs";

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
const fields = { product_name: "Test shoe", style_code: "TEST-001", size: "9W", size_system: "US women", item_type: "Footwear", purchased_from: "S1", source_custom: "", tax_choice: "13", purchase_date: "2026-10-30", quantity: "2", price_paid: "94.00", total_cost: "106.22", gtin: "0012345678905", receipt_reference: "test receipt" };
const id = "11111111-1111-4111-8111-111111111111";
const response = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture({ storage = memoryStorage(), sessionStorage = memoryStorage(), send = null, duplicates = [], failConfirm = false } = {}) {
  const nodes = new Map(), inputs = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const form = get("#purchase-form");
  form.elements = { namedItem: name => { if (!inputs.has(name)) { const element = new Element(); element.name = name; inputs.set(name, element); } return inputs.get(name); } };
  for (const [name, value] of Object.entries(fields)) form.elements.namedItem(name).value = value;
  const document = { querySelector: get, createElement: () => new Element() }, window = new Element();
  window.confirm = () => true;
  form.reset = () => {
    for (const element of inputs.values()) element.value = "";
    form.elements.namedItem("item_type").value = "Footwear";
    form.elements.namedItem("quantity").value = "1";
  };
  const calls = [];
  let didSave = false;
  const network = async (url, options) => {
    const body = options.body && JSON.parse(options.body);
    calls.push({ url, body });
    if (send) return send(url, options, calls);
    if (url === "/api/inventory") return response({ units: [], mode: "local_test", purchase_sources: ["S1", "S3"] });
    if (url.endsWith("/review")) return response({ purchase: body, review_token: "signed-review", possible_duplicates: duplicates, existing_ids: didSave ? ["INV-000001", "INV-000002"] : [], batch_price_paid: "188.00", batch_total_cost: "212.44" });
    if (url.endsWith("/confirm")) {
      const created = !didSave; didSave = true;
      if (failConfirm && created) throw new Error("Connection lost after server saved");
      return response({ inventory_ids: ["INV-000001", "INV-000002"], created });
    }
    throw new Error("Unexpected endpoint");
  };
  bootInventory({ document, window, storage, sessionStorage, fetch: network, uuid: () => id });
  return { get, form, field: name => form.elements.namedItem(name), calls, storage, window };
}

test("style purchase stores catalogue sizes in a draft separate from scanned batches", () => {
  const window = { localStorage: memoryStorage() };
  const scanned = { version: 1, id, rows: [], date: "", store: "", price: "" };
  const sizeOptions = styleSizeOptions([{ size: "9W", size_system: "US women" }, null, { size: "", size_system: "" }]);
  assert.deepEqual(sizeOptions, [{ size: "9W", size_system: "US women" }]);
  const style = { ...scanned, id: "22222222-2222-4222-8222-222222222222", styleSizes: sizeOptions,
    rows: [{ id, quantity: 0, price_paid: "", total_cost: "", details: {
      product_name: "Test shoe", style_code: "TEST-001", size: "", size_system: "", item_type: "Footwear",
    } }],
  };
  assert.equal(saveDraft(window, scanned), true);
  assert.equal(saveDraft(window, style, true), true);
  assert.equal(loadDraft(window).id, scanned.id);
  assert.deepEqual(loadDraft(window, true).styleSizes, sizeOptions);
  assert.equal(saveDraft(window, null, true), true);
  assert.equal(loadDraft(window, true), null);
  assert.equal(loadDraft(window).id, scanned.id);
});

test("discard clears only the unfinished purchase and leaves saved data alone", async () => {
  const app = fixture();
  const key = "inventoryiq-phone-purchase-v1";
  const orderKey = `${key}:stockx:OTHER`;
  app.storage.setItem(orderKey, "other draft");
  await app.form.emit("input", { target: app.field("product_name") });
  assert.equal(app.get("#discard-purchase").hidden, false);
  app.window.confirm = () => false;
  await app.get("#discard-purchase").emit("click");
  assert.equal(app.field("product_name").value, fields.product_name);
  assert.ok(app.storage.getItem(key));
  app.window.confirm = () => true;
  await app.get("#discard-purchase").emit("click");
  assert.equal(app.field("product_name").value, "");
  assert.equal(app.field("purchased_from").value, "");
  assert.equal(app.storage.getItem(key), null);
  assert.equal(app.storage.getItem(orderKey), "other draft");
  assert.equal(app.get("#discard-purchase").hidden, true);
  assert.ok(app.calls.every(call => call.url === "/api/inventory"));
});

test("ordinary purchase saves on the first tap and locks until the next purchase", async () => {
  const app = fixture();
  await app.form.emit("submit");
  assert.equal(app.get("#purchase-review").hidden, true);
  await app.form.emit("submit");
  assert.equal(app.calls.filter(call => call.url.endsWith("/confirm")).length, 1);
  assert.match(app.get("#intake-status").textContent, /INV-000001, INV-000002/);
  assert.equal(app.field("total_cost").disabled, true);
  await app.get("#new-purchase").emit("click");
  assert.equal(app.field("total_cost").value, "");
  assert.equal(app.field("purchased_from").value, fields.purchased_from);
  assert.equal(app.field("product_name").disabled, false);
});

test("lost confirmation response preserves request and retrieves original IDs on retry", async () => {
  const app = fixture({ failConfirm: true });
  await app.form.emit("submit");
  assert.match(app.get("#intake-status").textContent, /Save purchase to retry safely/);
  assert.equal(app.get("#discard-purchase").hidden, true);
  assert.equal(JSON.parse(app.storage.getItem("inventoryiq-phone-purchase-v1")).confirmationPending, true);
  await app.get("#discard-purchase").emit("click");
  assert.ok(app.storage.getItem("inventoryiq-phone-purchase-v1"));
  await app.form.emit("submit");
  const attempts = app.calls.filter(call => call.url.endsWith("/confirm"));
  assert.equal(attempts.length, 2);
  assert.deepEqual(attempts[0].body.purchase, attempts[1].body.purchase);
  assert.match(app.get("#intake-status").textContent, /Already saved/);
});

test("reloaded draft keeps the same request ID and never submits automatically", async () => {
  const first = fixture({ failConfirm: true });
  await first.form.emit("submit");
  const second = fixture({ storage: first.storage });
  await flush();
  assert.equal(second.calls.filter(call => call.url.endsWith("/confirm")).length, 0);
  await second.form.emit("submit");
  assert.equal(second.calls.find(call => call.url.endsWith("/review")).body.request_id, id);
});

test("possible duplicate requires explicit acknowledgement before confirmation", async () => {
  const app = fixture({ duplicates: ["INV-000099"] });
  await app.form.emit("submit");
  await app.get("#confirm-purchase").emit("click");
  assert.equal(app.calls.filter(call => call.url.endsWith("/confirm")).length, 0);
  assert.match(app.get("#duplicate-note").textContent, /INV-000099/);
  app.get("#duplicate-ack").checked = true;
  await app.get("#confirm-purchase").emit("click");
  assert.equal(app.calls.find(call => call.url.endsWith("/confirm")).body.acknowledge_duplicates, true);
});

test("editing after duplicate detection invalidates confirmation", async () => {
  const app = fixture({ duplicates: ["INV-000099"] });
  await app.form.emit("submit");
  app.field("total_cost").value = "1.00";
  await app.form.emit("input");
  await app.get("#confirm-purchase").emit("click");
  assert.equal(app.calls.filter(call => call.url.endsWith("/confirm")).length, 0);
});

test("blocked browser storage prevents writes and explains request recovery requirement", async () => {
  const app = fixture({ storage: { getItem() { return null; }, setItem() { throw new Error("storage disabled"); } } });
  await app.form.emit("submit");
  assert.match(app.get("#intake-status").textContent, /storage is off/);
  assert.equal(app.calls.filter(call => call.url.endsWith("/review")).length, 0);
});

test("corrected catalog identities become manual records without stale StockX links", () => {
  const product = { title: fields.product_name, style_code: fields.style_code, variant_value: fields.size, size_system: fields.size_system, gtin: fields.gtin, product_id: id, variant_id: "22222222-2222-4222-8222-222222222222" };
  assert.equal(purchaseFromFields(fields, id, product).stockx_product_id, id);
  assert.equal(purchaseFromFields({ ...fields, size: "10" }, id, product).stockx_product_id, "");
  assert.equal(purchaseFromFields(fields, id).stockx_variant_id, "");
});

test("expired authentication, HTML and malformed JSON give recoverable messages", async () => {
  await assert.rejects(readInventoryResponse(response({}, 401)), /Signed out/);
  await assert.rejects(readInventoryResponse(new Response("<html>gateway</html>", { status: 502 })), /No reply/);
  await assert.rejects(readInventoryResponse(new Response("{", { headers: { "Content-Type": "application/json" } })), /Unreadable reply/);
});

test("catalog handoff pre-fills a new purchase without any save", async () => {
  const sessionStorage = memoryStorage();
  sessionStorage.setItem("inventoryiq-intake-product", JSON.stringify({ gtin: fields.gtin, product: { title: "From scanner", style_code: "SCAN-001", variant_value: "12.5", size_system: "us m" } }));
  const app = fixture({ sessionStorage });
  assert.equal(app.field("product_name").value, "From scanner");
  assert.equal(app.field("size").value, "12.5");
  assert.equal(app.field("size_system").value, "us m");
  assert.equal(app.calls.filter(call => call.url.includes("/intake/")).length, 0);
  assert.equal(sessionStorage.getItem("inventoryiq-intake-product"), null);
});

test("saved inventory is rendered with text only, including untrusted product names", async () => {
  const app = fixture({ send: async () => response({ units: [{ ...fields, currency: "CAD", product_name: "<img src=x onerror=alert(1)>", inventory_id: "INV-000001", status: "Pending" }], mode: "local_test" }) });
  await flush();
  assert.match(app.get("#inventory-list").children[0].children[0].children[1].textContent, /<img/);
  assert.equal(app.get("#inventory-list").children.length, 1);
});

test("after starting another purchase, a new scanner handoff fills the blank draft and retains purchase source", async () => {
  const storage = memoryStorage(), sessionStorage = memoryStorage();
  const first = fixture({ storage, sessionStorage });
  await first.form.emit("submit");
  await first.get("#confirm-purchase").emit("click");
  await first.get("#new-purchase").emit("click");
  sessionStorage.setItem("inventoryiq-intake-product", JSON.stringify({ gtin: fields.gtin, product: { title: "Second scanned shoe", style_code: "SCAN-002", variant_value: "11", size_system: "us m" } }));
  const second = fixture({ storage, sessionStorage });
  assert.equal(second.field("product_name").value, "Second scanned shoe");
  assert.equal(second.field("purchased_from").value, fields.purchased_from);
  assert.equal(second.field("total_cost").value, "");
  assert.equal(second.field("quantity").value, "1");
});

test("scanner handoff never silently replaces an unfinished purchase", async () => {
  const storage = memoryStorage(), sessionStorage = memoryStorage();
  const first = fixture({ storage, sessionStorage });
  await first.form.emit("input");
  sessionStorage.setItem("inventoryiq-intake-product", JSON.stringify({ gtin: fields.gtin, product: { title: "Other shoe" } }));
  const second = fixture({ storage, sessionStorage });
  assert.equal(second.field("product_name").value, fields.product_name);
  assert.match(second.get("#intake-status").textContent, /unsaved purchase/);
});

test("tax and final cost autofill by default at the youth boundary", async () => {
  const app = fixture();
  app.field("price_paid").value = "100.00";
  app.field("size").value = "6Y";
  await app.form.emit("input", { target: app.field("size") });
  assert.equal(app.field("tax_choice").value, "5");
  assert.equal(app.field("total_cost").value, "105.00");
  app.field("size").value = "6.5Y";
  await app.form.emit("input", { target: app.field("size") });
  assert.equal(app.field("tax_choice").value, "13");
  assert.equal(app.field("total_cost").value, "113.00");
});

test("GST/HST selector overrides autofill, while receipt correction survives unrelated edits", async () => {
  const app = fixture({ duplicates: ["INV-000099"] });
  app.field("price_paid").value = "100.00";
  app.field("tax_choice").value = "5";
  await app.form.emit("change", { target: app.field("tax_choice") });
  assert.equal(app.field("total_cost").value, "105.00");
  app.field("total_cost").value = "106.01";
  await app.form.emit("input", { target: app.field("total_cost") });
  app.field("receipt_reference").value = "REFERENCE";
  await app.form.emit("input", { target: app.field("receipt_reference") });
  assert.equal(app.field("total_cost").value, "106.01");
  await app.form.emit("submit");
  let review = app.calls.filter(call => call.url.endsWith("/review")).at(-1).body;
  assert.equal(review.tax_mode, "gst"); assert.equal(review.cost_mode, "manual");
  await app.get("#automatic-tax").emit("click");
  assert.equal(app.field("total_cost").value, "113.00");
  await app.form.emit("submit");
  review = app.calls.filter(call => call.url.endsWith("/review")).at(-1).body;
  assert.equal(review.tax_mode, "auto"); assert.equal(review.cost_mode, "auto");
});

test("source dropdown loads existing sources and custom entry supplies both internal fields", async () => {
  const app = fixture();
  await flush();
  assert.ok(app.field("purchased_from").children.some(option => option.value === "S3"));
  const optionValues = app.field("purchased_from").children.map(option => option.value);
  assert.ok(optionValues.indexOf("S1") < optionValues.indexOf("S3"), "preserve frequency order from server instead of sorting alphabetically");
  app.field("purchased_from").value = "__custom__";
  app.field("source_custom").value = "Private seller";
  await app.form.emit("change", { target: app.field("purchased_from") });
  assert.equal(app.get("#source-custom-label").hidden, false);
  await app.form.emit("submit");
  const review = app.calls.find(call => call.url.endsWith("/review")).body;
  assert.equal(review.location, "Private seller"); assert.equal(review.retailer, "Private seller");
  assert.equal("purchased_from" in review, false);
});

test("legacy draft recovers the original request payload before and after another reload", async () => {
  const storage = memoryStorage();
  const legacy = { ...fields, retailer: "Brand full name", location: "S1" };
  delete legacy.purchased_from; delete legacy.source_custom; delete legacy.tax_choice;
  storage.setItem("inventoryiq-phone-purchase-v1", JSON.stringify({ requestId: id, fields: legacy, saved: false, catalog: null }));
  const first = fixture({ storage, failConfirm: true });
  await first.form.emit("submit");
  const payload = first.calls.find(call => call.url.endsWith("/review")).body;
  assert.equal(payload.retailer, "Brand full name"); assert.equal(payload.location, "S1");
  assert.equal("tax_mode" in payload, false);
  const second = fixture({ storage });
  await second.form.emit("submit");
  assert.deepEqual(second.calls.find(call => call.url.endsWith("/review")).body, payload);
});

test("scanned children's streetwear prefills Apparel and automatically uses GST", () => {
  const sessionStorage = memoryStorage();
  sessionStorage.setItem("inventoryiq-intake-product", JSON.stringify({ gtin: fields.gtin, product: { title: "Brand Kids Hoodie", style_code: "KIDS-001", variant_value: "M", product_type: "streetwear" } }));
  const app = fixture({ sessionStorage });
  assert.equal(app.field("item_type").value, "Apparel");
  assert.equal(app.field("tax_choice").value, "5");
  assert.equal(app.field("total_cost").value, "98.70");
});

test("the isolated test preview keeps the receipt reference field", async () => {
  const app = fixture();
  app.field("receipt_reference").value = "R-1";
  await flush(); await flush();
  assert.equal(app.get("#receipt-reference-label").hidden, false);
  await app.form.emit("submit");
  assert.equal(app.calls.find(call => call.url.endsWith("/review")).body.receipt_reference, "R-1");
});
