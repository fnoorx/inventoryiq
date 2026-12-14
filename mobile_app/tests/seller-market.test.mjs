import test from "node:test";
import assert from "node:assert/strict";
import { imageUrl, readMarketResponse, SellerMarkets } from "../static/seller-market.mjs";

const gtin = "0040000000013";
const code = { gtin, key: gtin.padStart(14, "0") };
const product = { product_id: "11111111-1111-4111-8111-111111111111", variant_id: "22222222-2222-4222-8222-222222222222", title: "Synthetic test shoe", variant_value: "9W" };
const image = "https://images.stockx.com/images/Synthetic-Product.jpg?w=480";
const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const report = (scope = "size") => ({
  gtin, product_id: product.product_id, variant_id: scope === "size" ? product.variant_id : null,
  scope, viewer_context: "SELLER", currency: "CAD", market: "CA", image_url: image, status: "partial",
  message: "Observed sales only", observed_sales_count: 1, observed_average_sale_price: "100.01",
  stockx_summary: { sales_count: 2, average_sale_price: "99.00", period: "StockX reporting window (not specified)" },
  fetched_at: "2026-11-02T12:00:00Z",
  last_90_days: { window_start: "2026-08-04T12:00:00Z", window_end: "2026-11-02T12:00:00Z",
    complete: false, sales_count: null, average_sale_price: null, observed_sales_count: 1, observed_average_sale_price: "100.01" },
  monthly_sales: [{ month: "2026-10", complete: false, sales_count: null, average_sale_price: null, observed_sales_count: 1, observed_average_sale_price: "100.01" }],
  sales: [{ sale_id: null, variant_id: product.variant_id, currency: "CAD", sold_at: "2026-10-15T12:00:00Z", price: "100.01", size: "9W" }],
});

test("seller-only response keeps provider cards separate from monthly observed figures", async () => {
  const result = await readMarketResponse(json(report()), code, product, "size");
  assert.equal(result.stockx_summary.sales_count, 2);
  assert.equal(result.monthly_sales[0].sales_count, null);
  assert.equal(result.monthly_sales[0].observed_sales_count, 1);
  assert.equal(result.last_90_days.observed_sales_count, 1);
  assert.equal(result.image_url, image);
});

test("buyer, other currency/market/identity/scope replies are rejected", async () => {
  for (const change of [{ viewer_context: "BUYER" }, { viewer_context: undefined }, { currency: "USD" }, { market: "US" },
    { product_id: product.variant_id }, { variant_id: product.product_id }, { scope: "product" }, { gtin: "0040000000037" }]) {
    await assert.rejects(readMarketResponse(json({ ...report(), ...change }), code, product, "size"), /didn't match/);
  }
  assert.equal((await readMarketResponse(json(report("product")), code, product, "product")).variant_id, null);
});

test("missing/invalid prices and counts never become zero", async () => {
  for (const change of [{ observed_sales_count: -1 }, { observed_average_sale_price: "NaN" }, { observed_average_sale_price: 100 },
    { stockx_summary: { sales_count: 0, average_sale_price: "0" } }, { observed_sales_count: 2 }]) {
    await assert.rejects(readMarketResponse(json({ ...report(), ...change }), code, product, "size"));
  }
});

test("90-day highlights reject missing, fabricated or inconsistent counts and prices", async () => {
  const recent = report().last_90_days;
  for (const change of [
    { last_90_days: undefined },
    { last_90_days: { ...recent, observed_sales_count: 2 } },
    { last_90_days: { ...recent, observed_average_sale_price: null } },
    { last_90_days: { ...recent, sales_count: 1 } },
    { last_90_days: { ...recent, window_start: "2026-08-05T12:00:00Z" } },
  ]) await assert.rejects(readMarketResponse(json({ ...report(), ...change }), code, product, "size"), /90-day/);
});

test("image URLs accept only StockX CDN images and never executable or credential URLs", async () => {
  for (const url of ["javascript:alert(1)", "https://images.stockx.com.evil.test/images/a.jpg", "https://user:secret@images.stockx.com/images/a.jpg", "http://images.stockx.com/images/a.jpg", "https://images.stockx.com/other/a.jpg"]) {
    assert.equal(imageUrl(url), null);
    assert.equal((await readMarketResponse(json({ ...report(), image_url: url }), code, product, "size")).image_url, null);
  }
});

test("HTML, malformed replies and preview expiry are explicit errors", async () => {
  await assert.rejects(readMarketResponse(new Response("<html>login</html>"), code, product, "size"), /Market data unavailable/);
  await assert.rejects(readMarketResponse(new Response("broken", { headers: { "Content-Type": "application/json" } }), code, product, "size"), /unreadable/);
  await assert.rejects(readMarketResponse(json({ error: "Sign in again", sign_in_required: true }, 401), code, product, "size"), error => error.signInRequired);
});

test("separate scope requests use only barcode/scope and do not silently fall back", async t => {
  const original = globalThis.fetch; t.after(() => { globalThis.fetch = original; });
  const calls = [];
  globalThis.fetch = async (url, options) => { const body = JSON.parse(options.body); calls.push({ url, body, headers: options.headers }); return json(report(body.scope)); };
  const markets = new SellerMarkets(() => {});
  await markets.lookup(code, product);
  await markets.lookup(code, product);
  await markets.lookup(code, product, "product");
  assert.deepEqual(calls.map(call => call.body), [{ gtin }, { gtin, scope: "size" }, { gtin, scope: "product" }]);
  assert.equal(calls[0].url, "/api/market/live");
  assert.deepEqual(calls[0].headers, { "Content-Type": "application/json", "X-Scan-Request": "1" });
  assert.equal(calls[1].headers["X-Scan-Request"], "1");
});

test("discarding/backgrounding aborts market lookup and ignores late data", async t => {
  const original = globalThis.fetch; t.after(() => { globalThis.fetch = original; });
  let release, signal;
  globalThis.fetch = (url, options) => {
    if (url === "/api/market/live") return Promise.resolve(json({ enabled: false }));
    signal = options.signal; return new Promise(resolve => { release = resolve; });
  };
  const markets = new SellerMarkets(() => {});
  const pending = markets.lookup(code, product);
  markets.reset(); assert.equal(signal.aborted, true);
  release(json(report())); await pending;
  assert.equal(markets.records.size, 0);
});

test("unsafe names and sales sizes render as text while product identity and image stay separate", async t => {
  const original = { document: globalThis.document, fetch: globalThis.fetch };
  t.after(() => { globalThis.document = original.document; globalThis.fetch = original.fetch; });
  class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    setAttribute(name, value) { this[name] = value; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    set innerHTML(_) { throw new Error("Unsafe HTML insertion"); }
  }
  globalThis.document = { createElement: tag => new Element(tag) };
  const data = report(); data.sales[0].size = "<img src=x onerror=alert(1)>";
  globalThis.fetch = async () => json(data);
  const markets = new SellerMarkets(() => {});
  await markets.lookup(code, product);
  markets.live.set(gtin, {state:"ready", prices:{lowest_ask:"245", highest_bid:null, flex_lowest_ask:"230.5", beat_us:"229"}});
  const parent = new Element("div"); markets.mountImage(parent, code, product); markets.mount(parent, code, product);
  const all = [];
  const walk = element => { all.push(element); element.children.forEach(walk); }; walk(parent);
  assert.ok(all.some(element => element.textContent === data.sales[0].size));
  const picture = all.find(element => element.tag === "img");
  assert.equal(picture.src, image); assert.equal(picture.crossOrigin, "anonymous");
  picture.listeners.error();
  assert.equal(parent.children[0].children[0].textContent, "Image unavailable");
  assert.ok(all.some(element => element.textContent === "Sales · 90 days"));
  assert.ok(all.some(element => element.textContent === "1+"));
  assert.ok(!all.some(element => /seen|before fees|sales StockX shows/i.test(element.textContent)));
  assert.ok(all.some(element => element.textContent === "All sizes"));
  assert.ok(all.some(element => element.textContent === "Oct 2026") && all.some(element => element.tag === "meter" && element.value === "1"));
  assert.equal(parent.children[0].className, "product-image");
  assert.equal(parent.children[1].className, "seller-market");
  const prices = all.find(element => element.className === "market-price-grid");
  assert.deepEqual(prices.children.map(tile => tile.children.map(cell => cell.textContent)),
    [["Ask", "$245.00"], ["Bid", "—"], ["Flex", "$230.50"], ["Beat US", "$229.00"]]);
  assert.equal(prices.children[1].children[1]["aria-label"], "Unavailable");
});

const month = (name, observed, average = observed ? "100.00" : null) =>
  ({ month: name, complete: false, sales_count: null, average_sale_price: null, observed_sales_count: observed, observed_average_sale_price: average });

test("monthly rows list every month newest first, with empty months shown as 0", async () => {
  const { monthlyRows } = await import("../static/seller-market.mjs");
  const months = [month("2026-08", 2, "90.00"), month("2026-09", 0), month("2026-10", 0), month("2026-11", 1, "120.00")];
  const rows = monthlyRows({ status: "partial", history_limit: 50, observed_sales_count: 50, fetched_at: "2026-11-17T05:00:00Z", monthly_sales: months });
  assert.deepEqual(rows.map(row => [row.label, row.countText, row.average]), [
    ["Nov 2026 (so far)", "1", "120.00"], ["Oct 2026", "0", null], ["Sep 2026", "0", null], ["Aug 2026", "2+", "90.00"]]);
  // Fewer sales than the limit means StockX's list was not cut off, so the oldest month is exact.
  const full = monthlyRows({ status: "partial", history_limit: 50, observed_sales_count: 3, fetched_at: "2026-11-17T05:00:00Z", monthly_sales: months });
  assert.equal(full.at(-1).countText, "2");
  assert.equal(full.some(row => row.atLeast), false);
});

test("a monthly reply with a missing month or mismatched average is rejected", async () => {
  const gap = { ...report(), monthly_sales: [month("2026-08", 0), month("2026-10", 1, "100.01")] };
  await assert.rejects(readMarketResponse(json(gap), code, product, "size"), /monthly seller figures/);
  const zeroWithPrice = { ...report(), monthly_sales: [month("2026-09", 0, "50.00"), month("2026-10", 1, "100.01")] };
  await assert.rejects(readMarketResponse(json(zeroWithPrice), code, product, "size"), /monthly seller figures/);
  const ok = { ...report(), monthly_sales: [month("2026-09", 0), month("2026-10", 1, "100.01")] };
  assert.equal((await readMarketResponse(json(ok), code, product, "size")).monthly_sales.length, 2);
});

test("live StockX prices validate exact CAD amounts and stay off when unconfigured", async () => {
  const { readLiveResponse } = await import("../static/seller-market.mjs");
  const reply = (status, body) => ({ status, ok: status < 400, json: async () => body });
  assert.equal(await readLiveResponse(reply(404, { error: "Not found." }), "0040000000013"), null);
  const good = { gtin: "0040000000013", currency: "CAD", lowest_ask: "245", highest_bid: "200", flex_lowest_ask: null, beat_us: null };
  assert.deepEqual(await readLiveResponse(reply(200, good), "0040000000013"), good);
  await assert.rejects(readLiveResponse(reply(200, { ...good, lowest_ask: 245 }), "0040000000013"));
  await assert.rejects(readLiveResponse(reply(200, { ...good, gtin: "other" }), "0040000000013"));
  await assert.rejects(readLiveResponse(reply(503, { error: "Live prices unavailable." }), "0040000000013"), /Live prices unavailable/);
});
