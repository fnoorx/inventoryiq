import test from "node:test";
import assert from "node:assert/strict";
import { bootListingLinks } from "../static/listing-links.mjs";

class Element {
  value = ""; textContent = ""; hidden = true; handlers = new Map();
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const reply = value => new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } });
const id = "11111111111141118111111111111111";
const config = { enabled: true, scope: "isolated_test", csrf_token: "a".repeat(43) };
const review = { scope: "isolated_test", inventory_id: "INV-000001", listing_id: "copied-listing",
  review_token: "signed", expires_in_seconds: 600,
  changes: [{ inventory_id: "INV-000001", field: "stockx_listing_id", old_value: null, new_value: "copied-listing" }] };
const result = { request_id: id, inventory_id: "INV-000001", listing_id: "copied-listing", status: "succeeded" };
async function fixture(send, saved = new Map()) {
  const nodes = new Map();
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  await bootListingLinks({ document: { querySelector: get }, fetch: send,
    storage: { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) },
    randomUUID: () => "11111111-1111-4111-8111-111111111111" });
  return { get, saved, click: key => get(key).handlers.get("click")() };
}

test("default-off listing controls stay hidden", async () => {
  const view = await fixture(async () => reply({ enabled: false }));
  assert.equal(view.get("#listing-links-controls").hidden, true);
});

test("review and explicit confirmation preserve exact IDs and durable UUID", async () => {
  const calls = [];
  const view = await fixture(async (url, options) => {
    calls.push([url, options]);
    return reply(calls.length === 1 ? config : calls.length === 2 ? review : result);
  });
  view.get("#listing-links-inventory").value = "INV-000001";
  view.get("#listing-links-listing").value = "copied-listing";
  await view.click("#listing-links-review");
  assert.equal(calls.length, 2);
  assert.equal(view.get("#listing-links-confirm").hidden, false);
  assert.match(view.get("#listing-links-summary").textContent, /INV-000001/);
  await view.click("#listing-links-confirm");
  assert.equal(JSON.parse(calls[2][1].body).request_id, id);
  assert.equal(calls[2][1].headers["X-CSRF-Token"], config.csrf_token);
  assert.equal(view.saved.size, 0);
});

test("lost reply reload recovers the same saved request without another POST", async () => {
  const saved = new Map(); let writes = 0;
  const first = await fixture(async url => {
    if (url.endsWith("config")) return reply(config);
    if (url.endsWith("review")) return reply(review);
    writes++; throw new Error("Lost reply");
  }, saved);
  first.get("#listing-links-inventory").value = "INV-000001";
  first.get("#listing-links-listing").value = "copied-listing";
  await first.click("#listing-links-review");
  await first.click("#listing-links-confirm");
  assert.equal(saved.size, 1);
  const second = await fixture(async url => reply(url.endsWith("config") ? config : result), saved);
  await second.click("#listing-links-check");
  assert.equal(writes, 1);
  assert.equal(saved.size, 0);
  assert.match(second.get("#listing-links-status").textContent, /succeeded/);
});
