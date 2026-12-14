import test from "node:test";
import assert from "node:assert/strict";
import { normalizeProduct, ProductLookups, readProductResponse } from "../static/product-lookup.mjs";
import { ScanSession, restoreHistory } from "../static/scan-state.mjs";

const gtin = "0040000000013";
const code = { gtin, format: "EAN13", key: gtin.padStart(14, "0") };
const product = {
  gtin, product_id: "11111111-1111-4111-8111-111111111111", variant_id: "22222222-2222-4222-8222-222222222222",
  title: "Synthetic Test Shoe", brand: "Brand", style_code: "TEST01-001", variant_value: "W 10.5", size: "10.5", size_system: "us w",
  stockx_url: "https://stockx.com/synthetic-test-shoe", is_flex_eligible: false, is_direct_eligible: null, warnings: [],
};
const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const matched = () => json({ status: "matched", gtin, product });

test("catalog result preserves size system and unknown eligibility", async () => {
  const result = await readProductResponse(matched(), gtin);
  assert.equal(result.state, "matched");
  assert.equal(result.product.size_system, "us w");
  assert.equal(result.product.variant_value, "W 10.5");
  assert.equal(result.product.is_flex_eligible, false);
  assert.equal(result.product.is_direct_eligible, null);
});

test("not found and incomplete remain explicitly unmatched", async () => {
  for (const status of ["not_found", "incomplete"]) {
    const result = await readProductResponse(json({ status, gtin, message: "Check the box." }), gtin);
    assert.equal(result.state, status); assert.equal(result.product, null);
  }
});

test("wrong barcode, partial matches, and malformed replies cannot become product evidence", async () => {
  await assert.rejects(readProductResponse(json({ status: "matched", gtin: "0040000000037", product }), gtin), /didn't match this barcode/);
  await assert.rejects(readProductResponse(json({ status: "matched", gtin, product: { ...product, title: "" } }), gtin), /Incomplete product details/);
  await assert.rejects(readProductResponse(new Response("broken", { headers: { "Content-Type": "application/json" } }), gtin), /Lookup failed/);
  await assert.rejects(readProductResponse(new Response("<html>login</html>"), gtin), /Lookup failed/);
});

test("only preview auth expiry requests login, not StockX auth failures", async () => {
  await assert.rejects(readProductResponse(json({ error: "Refresh preview", sign_in_required: true }, 401), gtin), error => error.signInRequired === true);
  await assert.rejects(readProductResponse(json({ error: "StockX authorization unavailable" }, 503), gtin), error => !error.signInRequired);
});

test("unsafe external URLs are stripped from catalog and restored history", () => {
  for (const stockx_url of ["javascript:alert(1)", "https://stockx.com.evil.invalid/x", "https://user:secret@stockx.com/x"]) {
    assert.equal(normalizeProduct({ ...product, stockx_url }, gtin).stockx_url, "");
  }
});

test("confirmed product details restore under the same test scan; wrong GTIN metadata is discarded", () => {
  const session = new ScanSession(); session.detect([code]);
  session.accept(code.key, "TEST-one", "2026-10-29T12:00:00Z", product);
  assert.deepEqual(restoreHistory(session.serialize())[0].product, normalizeProduct(product, gtin));
  const stored = JSON.parse(session.serialize());
  stored.scans[0].product.gtin = "0040000000037";
  assert.equal(restoreHistory(JSON.stringify(stored))[0].product, undefined);
});

test("repeated requests for one candidate send one lookup; failures can be retried", async t => {
  const previous = globalThis.fetch; t.after(() => { globalThis.fetch = previous; });
  let calls = 0;
  globalThis.fetch = async () => { calls++; return calls === 1 ? json({ error: "Try later" }, 503) : matched(); };
  const state = new ProductLookups(() => {});
  await state.lookup(code); assert.equal(state.records.get(code.key).state, "error");
  await state.lookup(code); await state.lookup(code);
  assert.equal(state.records.get(code.key).state, "matched"); assert.equal(calls, 2);
});

test("discarding a reading aborts its lookup and ignores a late reply", async t => {
  const previous = globalThis.fetch; t.after(() => { globalThis.fetch = previous; });
  let release, signal;
  globalThis.fetch = async (_, options) => { signal = options.signal; return new Promise(resolve => { release = resolve; }); };
  const state = new ProductLookups(() => {});
  const pending = state.lookup(code);
  assert.equal(state.records.get(code.key).state, "loading");
  state.reset(); assert.equal(signal.aborted, true);
  release(matched()); await pending;
  assert.equal(state.records.size, 0);
});
