import test from "node:test";
import assert from "node:assert/strict";
import { bootStock, describeUnit } from "../static/stock.mjs";

class Element {
  constructor() { this.value = ""; this.hidden = false; this.children = []; this.handlers = new Map(); }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  emit(name) { return this.handlers.get(name)?.({ preventDefault() {} }); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
}
const response = body => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
const page = (patch = {}) => ({ mode: "local_test", units: [], total: 0, matched: 0, statuses: ["Pending", "Sold"], next_after: null, ...patch });
const unit = (id, name = "Synthetic shoe") => ({ inventory_id: id, product_name: name, style_code: "TEST", size: "6Y", currency: "CAD", total_cost: "10.50", status: "Pending", location: "S1" });
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture(send, location) {
  const nodes = new Map(), fields = new Map([["query", new Element()], ["status", new Element()], ["view", new Element()]]);
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  get("#stock-search").elements = { namedItem: name => fields.get(name) };
  const app = bootStock({ document: { querySelector: get, createElement: () => new Element() }, fetch: send, location });
  return { app, get, fields };
}

test("Operations links prefill one valid permanent inventory ID only", async () => {
  for (const [search, expected] of [
    ["?query=INV-000003", "INV-000003"], ["?query=INV-1000000", "INV-1000000"],
    ["?query=INV-000000", ""], ["?query=%3Cscript%3E", ""], ["?query=https%3A%2F%2Fevil.test", ""],
    ["?query=INV-000003&query=INV-000004", ""],
  ]) {
    const calls = [];
    const view = fixture(async url => { calls.push(url); return response(page()); }, { search });
    await flush();
    assert.equal(view.fields.get("query").value, expected);
    assert.equal(new URL(calls[0], "https://inventory.example").searchParams.get("query"), expected);
    if (expected) assert.equal(new URL(calls[0], "https://inventory.example").searchParams.get("view"), "all");
  }
});

test("missing costs and identity holds remain explicit", () => {
  assert.match(describeUnit({ total_cost: null, identity_hold: "duplicate ID", receipt_reference: "0000123" }), /Final cost needs review.*Receipt: 0000123.*Identity needs review/);
  assert.doesNotMatch(describeUnit({ total_cost: null }), /0\.00/);
});
test("pending sync stays out of inventory cards while identity holds remain visible", async () => {
  const row = {...unit("INV-000001"), sheet_sync_status: "pending", identity_hold: "duplicate ID"};
  const view = fixture(async () => response(page({total: 1, matched: 1, units: [row]})));
  await flush();
  const text = node => [node.textContent, ...node.children.map(text)].join(" ");
  for (const id of ["#stock-list", "#stock-mobile-list"]) {
    assert.match(text(view.get(id)), /Check identity/);
    assert.doesNotMatch(text(view.get(id)), /Sheet pending/);
  }
});
test("pages append by ID and untrusted names render as text", async () => {
  const calls = [];
  const view = fixture(async url => { calls.push(url); return response(calls.length === 1
    ? page({ total: 2, matched: 2, units: [unit("INV-000001", "<img onerror=alert(1)>")], next_after: "INV-000001" })
    : page({ total: 2, matched: 2, units: [unit("INV-000001"), unit("INV-000002")] })); });
  await flush();
  assert.match(view.get("#stock-list").children[0].children[0].children[0].textContent, /<img/);
  assert.equal(view.get("#stock-list").children[0].children[1].textContent, "TEST");
  assert.equal(view.get("#stock-list").children[0].children[0].children[0].href, "/stock/INV-000001");
  const phone = view.get("#stock-mobile-list");
  assert.equal(phone.children[0].children[0].children[0].href, "/stock/INV-000001");
  assert.equal(phone.children[0].children[0].children[1].textContent, "TEST · Size 6Y · INV-000001");
  assert.equal(new URL(calls[0], "https://example.test").searchParams.get("view"), "active");
  await view.app.refresh(true);
  assert.match(calls[1], /after=INV-000001/);
  assert.equal(view.get("#stock-list").children.length, 2);
  assert.equal(phone.children.length, 2);
  assert.equal(view.get("#stock-more").hidden, true);
});
test("business mode encodes the exact search and filter", async () => {
  const calls = [];
  const view = fixture(async url => { calls.push(url); return response(page({ mode: "business_readonly" })); });
  await flush();
  view.fields.get("query").value = "REF_100%"; view.fields.get("status").value = "Sold";
  await view.app.refresh();
  const params = new URL(calls[1], "https://example.test").searchParams;
  assert.equal(params.get("query"), "REF_100%"); assert.equal(params.get("status"), "Sold");
  assert.equal(params.get("view"), "all");
});
test("late responses cannot replace a newer search", async () => {
  let resolveFirst, count = 0;
  const view = fixture(async () => ++count === 1 ? new Promise(resolve => { resolveFirst = resolve; }) : response(page({ units: [unit("INV-000002")], total: 1, matched: 1 })));
  await view.app.refresh();
  resolveFirst(response(page({ units: [unit("INV-000001")], total: 1, matched: 1 })));
  await flush();
  assert.equal(view.get("#stock-list").children[0].children[7].children[0].textContent, "INV-000002");
});
test("HTML/auth/invalid replies are visible and never show fake records", async () => {
  for (const result of [new Response("gateway", { status: 502 }), response({}), new Response("{}", { status: 401 })]) {
    const view = fixture(async () => result);
    await flush();
    assert.equal(view.get("#stock-list").children.length, 0);
    assert.match(view.get("#stock-status").textContent, /reply|page|Signed out|Couldn't load/);
  }
});

test("stock page shows the shared attention pill and hides it quietly when unavailable", async () => {
  const { readFile } = await import("node:fs/promises");
  const html = await readFile(new URL("../static/stock.html", import.meta.url), "utf8");
  assert.match(html, /id="attention-link"[^>]*href="\/activity\?view=attention"[^>]*hidden/);
  assert.match(html, /<script type="module" src="\{\{ asset_url\('attention\.mjs'\) \}\}">/);
  const { bootAttention } = await import("../static/attention.mjs");
  const run = async send => {
    const nodes = { "#attention-link": { hidden: true }, "#attention-count": { textContent: "" } };
    const count = await bootAttention({ document: { querySelector: key => nodes[key] }, fetch: send });
    return { count, link: nodes["#attention-link"], badge: nodes["#attention-count"] };
  };
  const shown = await run(async () => response({ attention_count: 3 }));
  assert.equal(shown.count, 3); assert.equal(shown.link.hidden, false); assert.equal(shown.badge.textContent, "3");
  const absent = await run(async () => new Response("", { status: 404 }));
  assert.equal(absent.count, null); assert.equal(absent.link.hidden, true);
  const down = await run(async () => { throw new Error("offline"); });
  assert.equal(down.count, null); assert.equal(down.link.hidden, true);
});


test("typing aborts stale results immediately and debounces, while filters refresh immediately", async () => {
  let resolveFirst; const calls = [];
  const view = fixture((url, options) => {
    calls.push({url, signal: options.signal});
    return calls.length === 1 ? new Promise(resolve => { resolveFirst = resolve; }) : Promise.resolve(response(page()));
  });
  view.fields.get("query").value = "shoe";
  view.fields.get("query").emit("input");
  assert.equal(calls[0].signal.aborted, true);
  resolveFirst(response(page({ units: [unit("INV-000001")], total: 1, matched: 1 })));
  await flush();
  assert.equal(view.get("#stock-list").children.length, 0);
  await new Promise(resolve => setTimeout(resolve, 250));
  assert.equal(new URL(calls[1].url, "https://example.test").searchParams.get("query"), "shoe");
  view.fields.get("query").value = ""; view.fields.get("query").emit("input");
  view.fields.get("view").value = "all"; view.fields.get("view").emit("change");
  await flush();
  assert.equal(new URL(calls[2].url, "https://example.test").searchParams.get("query"), "");
  assert.equal(new URL(calls[2].url, "https://example.test").searchParams.get("view"), "all");
});
