import test from "node:test";
import assert from "node:assert/strict";
import { bootResearch, renderMarket, renderSource } from "../static/research.mjs";

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.textContent = ""; this.listeners = {}; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this[name] = value; }
}
globalThis.document = { createElement: tag => new Element(tag), querySelector: () => null };

const flatten = node => [node.textContent, ...node.children.flatMap(flatten)].join(" ");

test("research shows partial seller counts and never invents missing price", () => {
  const root = new Element("div");
  renderMarket(root, {
    status: "matched", inventory_id: null,
    product: { title: "<script>alert(1)</script>", style_code: "AB1234-100", variant_value: "9W", stockx_url: "javascript:alert(1)" },
    market: { status: "partial", image_url: "https://evil.example/image.jpg",
      last_90_days: { complete: false, observed_sales_count: 2, observed_average_sale_price: null },
      sales: [], monthly_sales: [], stockx_summary: null },
  });
  assert.match(flatten(root), /2\+/);
  assert.doesNotMatch(flatten(root), /seen|before fees|sales StockX shows/i);
  assert.match(flatten(root), /Unavailable/);
  assert.match(flatten(root), /<script>alert\(1\)<\/script>/);
  assert.equal(root.children.some(node => node.tag === "img" || node.tag === "a"), false);
});

test("source rows retain unknown profitability", () => {
  const root = new Element("div");
  renderSource(root, { status: "ready", result: { profitability_available: false,
    items: [{ name: "Brand shoe", style_codes: ["AB1234-100"], listed_price_cad: null, url: "https://www.store.example.test/products/test" }] } });
  assert.match(flatten(root), /Price unavailable/);
  assert.doesNotMatch(flatten(root), /estimated profit/);
});

test("FEED results show a readable saved time and flag snapshots older than seven days", () => {
  const root = new Element("div");
  renderSource(root, {source:"the_feed",status:"stale",stale:true,published_at:"2026-10-20T10:00:00Z",
    items:[{name:"Brand shoe",style_codes:[],listed_price_cad:null}]});
  assert.match(flatten(root), /Saved.*Oct.*20.*Older than 7 days/);
  assert.equal(root.children[0].children[0].children[0].dateTime, "2026-10-20T10:00:00Z");
});

test("FEED shows changes first with old and current prices and the rest in a list", () => {
  const root = new Element("div");
  renderSource(root, {source:"the_feed", items:[
    {name:"Existing shoe", change_type:"current", listed_price_cad:"100"},
    {name:"Jacket", change_type:"price_change", listed_price_cad:"75", previous_price_cad:"126"},
  ]});
  const [heading, changed, full] = root.children[0].children;
  assert.match(flatten(heading), /Price changes.*1/);
  assert.match(flatten(changed), /Jacket.*Current price.*\$75\.00.*↓ \$51\.00 · was \$126\.00.*Down \$51\.00 from \$126\.00/);
  assert.equal(full.tag, "details");
  full.open = true;
  full.listeners.toggle();
  assert.match(flatten(full), /Existing shoe/);
});

test("FEED labels an increase without crossing out the previous price", () => {
  const root = new Element("div");
  renderSource(root, {source:"the_feed", items:[
    {name:"Cleats", change_type:"price_change", listed_price_cad:"90.00", previous_price_cad:"87.60"},
  ]});
  const price = root.children[0].children[1].children[0].children[0].children[1];
  const comparison = price.children[2];
  assert.equal(comparison.tag, "span");
  assert.equal(comparison.children[0].textContent, "↑ $2.40 · was $87.60");
  assert.equal(comparison.children[0]["aria-hidden"], "true");
  assert.equal(comparison.children[1].textContent, "Up $2.40 from $87.60");
});

test("FEED groups and sorts new items and gives each exact style its own actions", () => {
  const root = new Element("div"), calls = [];
  const shoes = {category:"footwear", audience:"womens", change_type:"new"};
  const first = {...shoes, name:"Alpha shoe", style_codes:["AB1234-100"], listed_price_cad:"90",
    url:"https://ca.feed.store.example.test/alpha.html"};
  renderSource(root, {source:"the_feed", items:[
    {...shoes, name:"Zulu shoe"}, first,
    {name:"Shirt", change_type:"new", category:"apparel", audience:"kids", url:"https://other.example/shirt"},
  ]}, (...args) => calls.push(args));
  assert.match(flatten(root), /Apparel · Kids.*Shirt.*Footwear · Women’s.*Alpha shoe.*Zulu shoe/);
  const sections = root.children[0].children;
  const actions = sections[4].children[0].children[1];
  assert.equal(actions.children[0].href, first.url);
  assert.equal(actions.children[0]["aria-label"], "Open The FEED");
  assert.equal(actions.children[0].children[0].src, "/assets/feed.svg");
  assert.equal(actions.children[1]["aria-label"], "Open StockX");
  assert.equal(actions.children[1].children[0].src, "/assets/market.svg");
  actions.children[1].listeners.click();
  actions.children[2].listeners.click();
  assert.deepEqual(calls.map(([item, action]) => [item, action]), [[first, "stockx"], [first, "market"]]);
  assert.equal(sections[2].children[0].children.length, 1);
});

test("New FEED products show StockX and market actions only for verified links", async () => {
  const root = new Element("div"), calls = [];
  let finishLookup;
  const pending = new Promise(resolve => { finishLookup = resolve; });
  renderSource(root, {source:"the_feed", items:[
    {name:"Matched", change_type:"new", style_codes:["AB1234-100", "AB1234-200"]},
    {name:"Unmatched", change_type:"new", style_codes:["AB1234-300"]},
  ]}, (...args) => calls.push(args), code => code === "AB1234-100" ? pending : Promise.resolve(null));
  const [matched, unmatched] = root.children[0].children[2].children;
  assert.equal(matched.children.length, 1);
  assert.equal(unmatched.children.length, 1);
  finishLookup("https://stockx.com/verified-product");
  await new Promise(resolve => setImmediate(resolve));
  const [stockx, market] = matched.children[1].children;
  assert.equal(stockx.tag, "a");
  assert.equal(stockx.href, "https://stockx.com/verified-product");
  assert.equal(stockx.listeners.click, undefined);
  market.listeners.click();
  assert.deepEqual(calls[0][0].style_codes, ["AB1234-100"]);
  assert.equal(unmatched.children.length, 1);
});

test("LAUNCH ranking shows checkout totals, ROI, and excluded unknown money", () => {
  const root = new Element("div");
  renderSource(root, {source:"launch", ranking_mode:"budget", budget_cad:"30.30", candidate_count:3,
    total_checkout_price_cad:"10.10", total_profit_cad:"2.02", excluded_count:1,
    candidates:[{name:"<script>test</script>", size:"10", checkout_price_cad:"10.10", profit_cad:"2.02",
      seller_payout_cad:null, listed_price_cad:null, roi:"0.2", url:"javascript:alert(1)"},
      {name:"Unprofitable product", size:"11", profit_cad:"-2.00"}]});
  assert.match(flatten(root), /1 of 3 picked/);
  assert.match(flatten(root), /Checkout \$10\.10/);
  assert.match(flatten(root), /Profit \$2\.02/);
  assert.match(flatten(root), /1 excluded because pricing or the exact match was unavailable/);
  assert.doesNotMatch(flatten(root), /Unprofitable product/);
  assert.match(flatten(root), /ROI 20%/);
  assert.match(flatten(root), /<script>test<\/script>/);
});

function researchFixture() {
  const nodes = Object.fromEntries(["market-search", "market-status", "market-result", "source-status", "source-result", "launch-budget", "brand-category", "history-status", "history-list", "history-more", "history-launch", "history-brand"].map(id => [`#${id}`, new Element("div")]));
  const budget = {value:"30.30"};
  nodes["#launch-budget"].elements = {namedItem: () => budget};
  nodes["#launch-budget"].hidden = true;
  nodes["#brand-category"].value = "";
  nodes["#history-more"].hidden = true;
  const buttons = ["launch", "brand_catalogue"].map(source => Object.assign(new Element("button"), {dataset:{source}}));
  const latest = [Object.assign(new Element("button"), {dataset:{latestSource:"launch"}})];
  const document = {querySelector: selector => nodes[selector], querySelectorAll: selector => selector === "[data-source]" ? buttons : latest};
  return {nodes, budget, buttons, document, latest};
}

const reply = data => new Response(JSON.stringify(data), {headers:{"Content-Type":"application/json"}});
const submit = {preventDefault(){}};

test("budget form sends exact CAD text for saved LAUNCH job without restarting the scan", async () => {
  const fixture = researchFixture(), calls = [];
  bootResearch({document:fixture.document, send:async (url, options) => {
    calls.push({url, options});
    if (url.endsWith("/ranking")) return reply({status:"ready", ranking_mode:"budget", candidates:[], total_checkout_price_cad:"0.00", total_profit_cad:"0.00"});
    if (options?.method === "POST") return reply({id:"saved-job"});
    return reply({status:"ready", result:{candidates:[]}});
  }});
  await fixture.buttons[0].listeners.click();
  assert.equal(fixture.nodes["#launch-budget"].hidden, false);
  await fixture.nodes["#launch-budget"].listeners.submit(submit);
  assert.equal(calls.length, 3);
  assert.equal(calls[2].url, "/api/source-scans/launch/saved-job/ranking");
  assert.deepEqual(JSON.parse(calls[2].options.body), {budget_cad:"30.30"});
  assert.equal(calls[2].options.headers["X-Scan-Request"], "1");
  fixture.budget.value = "";
  await fixture.nodes["#launch-budget"].listeners.submit(submit);
  assert.deepEqual(JSON.parse(calls[3].options.body), {budget_cad:null});
});

test("saved source history stays unavailable when the server has no durable store", async () => {
  const fixture = researchFixture(), calls = [];
  bootResearch({document:fixture.document, send:async url => {
    calls.push(url);
    return reply({durable:false, jobs:[], next_after:null, message:"Durable source history is not configured on this server."});
  }});
  await fixture.nodes["#history-launch"].listeners.click();
  assert.deepEqual(calls, ["/api/source-scans/launch?limit=20"]);
  assert.match(fixture.nodes["#history-status"].textContent, /not configured/);
  assert.equal(fixture.nodes["#history-list"].children.length, 0);
  assert.equal(fixture.nodes["#history-more"].hidden, true);
});

test("saved scans paginate by cursor and open exact result without rerunning a source", async () => {
  const fixture = researchFixture(), calls = [], first = "a".repeat(32), second = "b".repeat(32);
  bootResearch({document:fixture.document, send:async url => {
    calls.push(url);
    if (url.endsWith(`/${first}`)) return reply({id:first, source:"launch", status:"ready", result:{profitability_available:false, items:[{name:"<script>saved</script>", style_codes:[], listed_price_cad:null}]}});
    if (url.includes("after=9")) return reply({durable:true, jobs:[{id:second, source:"launch", status:"unavailable", started_at:"2026-11-14T01:00:00Z"}], next_after:null});
    return reply({durable:true, jobs:[{id:first, source:"launch", status:"ready", started_at:"2026-11-14T02:00:00Z"}], next_after:"9"});
  }});
  await fixture.nodes["#history-launch"].listeners.click();
  assert.equal(fixture.nodes["#history-more"].hidden, false);
  await fixture.nodes["#history-list"].children[0].children[0].listeners.click();
  assert.match(flatten(fixture.nodes["#source-result"]), /no verified profitability results/);
  assert.doesNotMatch(flatten(fixture.nodes["#source-result"]), /<script>saved<\/script>/);
  assert.equal(fixture.nodes["#launch-budget"].hidden, true);
  await fixture.nodes["#history-more"].listeners.click();
  assert.equal(fixture.nodes["#history-list"].children.length, 2);
  assert.equal(fixture.nodes["#history-more"].hidden, true);
  assert.deepEqual(calls, ["/api/source-scans/launch?limit=20", `/api/source-scans/launch/${first}`, "/api/source-scans/launch?limit=20&after=9"]);
});

test("Latest results opens the saved profit list without starting a scan", async () => {
  const fixture = researchFixture(), calls = [], id = "a".repeat(32);
  bootResearch({document:fixture.document, send:async (url, options) => {
    calls.push({url, options});
    return reply({id, source:"launch", status:"ready", result:{candidates:[{name:"Profitable shoe", profit_cad:"25", checkout_price_cad:"80"}]}});
  }});
  await fixture.latest[0].listeners.click();
  assert.deepEqual(calls.map(({url, options}) => [url, options.method || "GET"]), [["/api/source-scans/launch/latest", "GET"]]);
  assert.match(flatten(fixture.nodes["#source-result"]), /Profitable shoe/);
  assert.equal(fixture.nodes["#launch-budget"].hidden, false);
});

test("switching scans hides budget control and ignores stale ranking replies", async () => {
  const fixture = researchFixture();
  let finishRanking;
  bootResearch({document:fixture.document, send:async (url, options) => {
    if (url.endsWith("/ranking")) return new Promise(resolve => { finishRanking = resolve; });
    if (options?.method === "POST") return reply({id:"saved-job"});
    return reply({status:"ready", result:{candidates:[{name:url.includes("brand_catalogue") ? "Brand current result" : "LAUNCH result"}]}});
  }});
  await fixture.buttons[0].listeners.click();
  const ranking = fixture.nodes["#launch-budget"].listeners.submit(submit);
  await fixture.buttons[1].listeners.click();
  finishRanking(reply({status:"ready", candidates:[{name:"Stale ranking"}]}));
  await ranking;
  assert.equal(fixture.nodes["#launch-budget"].hidden, true);
  assert.match(flatten(fixture.nodes["#source-result"]), /Brand current result/);
  assert.doesNotMatch(flatten(fixture.nodes["#source-result"]), /Stale ranking/);
});

test("FEED bulk control pins the snapshot and displays saved page results", async () => {
  const fixture = researchFixture(), calls = [], scheduled = [], id = "123456789abcdef0123456789abcdef0";
  for (const name of ["catalogue-check-card", "catalogue-check", "catalogue-check-status", "catalogue-check-result"])
    fixture.nodes[`#${name}`] = new Element("div");
  const discount = {value:"20.00"}, snapshotId = "a".repeat(64);
  fixture.nodes["#catalogue-check"].elements = {namedItem:() => discount};
  let reads = 0;
  bootResearch({document:fixture.document, newId:() => id, delay:fn => scheduled.push(fn), send:async (url, options) => {
    calls.push({url, options});
    if (url.endsWith("/capability")) return reply({available:true});
    if (url === "/api/source-scans/the_feed") return reply({snapshot_id:snapshotId});
    if (options?.method === "POST") return reply({request_id:id,status:"queued"});
    if (url.startsWith(`/api/catalogue/bulk/${id}?`)) return reply(++reads === 1
      ? {request_id:id,status:"pending",pages:[],pages_completed:0,next_after:null}
      : {request_id:id,status:"completed",pages_completed:1,next_after:null,pages:[{request:{step:0},page:{
        row:{product:"Test shoe",style_code:"ZZ0003-903"},reason:null,
        variants:[{size:"9W",lowest_ask:"200.00",highest_bid:null,estimated_profit:"35.25"}]}}]});
    throw new Error("Unexpected request");
  }});
  await new Promise(setImmediate);
  assert.equal(fixture.nodes["#catalogue-check-card"].hidden, false);
  await fixture.nodes["#catalogue-check"].listeners.submit(submit);
  assert.deepEqual(JSON.parse(calls[2].options.body), {request_id:id,snapshot_id:snapshotId,discount_percent:"20.00"});
  assert.equal(calls[2].options.headers["X-Scan-Request"], "1");
  assert.equal(scheduled.length, 1);
  scheduled.shift()();
  await new Promise(setImmediate);
  assert.match(fixture.nodes["#catalogue-check-status"].textContent, /Done/);
  assert.match(flatten(fixture.nodes["#catalogue-check-result"]), /35\.25/);
});

test("FEED style control stays hidden when no bridge is configured", async () => {
  const fixture = researchFixture();
  for (const name of ["catalogue-check-card", "catalogue-check", "catalogue-check-status", "catalogue-check-result"])
    fixture.nodes[`#${name}`] = new Element("div");
  bootResearch({document:fixture.document, send:async url => {
    assert.equal(url, "/api/catalogue/check/capability");
    return reply({available:false});
  }});
  await new Promise(setImmediate);
  assert.equal(fixture.nodes["#catalogue-check-card"].hidden, true);
});

test("bulk results stay bounded while progress polls and Load more replaces the page", async () => {
  const fixture = researchFixture(), scheduled = [], calls = [], id = "123456789abcdef0123456789abcdef0";
  for (const name of ["catalogue-check-card", "catalogue-check", "catalogue-check-status", "catalogue-check-result", "catalogue-check-more", "catalogue-check-previous"])
    fixture.nodes[`#${name}`] = new Element("div");
  fixture.nodes["#catalogue-check"].elements = {namedItem:() => ({value:"10"})};
  const page = step => ({request:{step}, finished_at:"2026-11-17T13:00:00Z", page:{
    row:{product:`Shoe ${step}`,style_code:"STYLE",listed_price_cad:null,listed_price:"100.00"},
    status:"complete",reason:null,variants:[{size:"9",lowest_ask:"200.00",discounted_list_price:"90.00",estimated_profit:"88.00"}]}});
  bootResearch({document:fixture.document, newId:() => id, delay:fn => scheduled.push(fn), send:async (url, options) => {
    calls.push({url, options});
    if (url.endsWith("/capability")) return reply({available:true});
    if (url === "/api/source-scans/the_feed") return reply({snapshot_id:"a".repeat(64)});
    if (options?.method === "POST") return reply({request_id:id,status:"queued"});
    const after = Number(new URL(url, "https://example.test").searchParams.get("after"));
    return reply({request_id:id,status:"pending",pages_completed:10000,next_after:after + 20,
                  pages:Array.from({length:20}, (_, n) => page(after + n + 1))});
  }});
  await new Promise(setImmediate);
  await fixture.nodes["#catalogue-check"].listeners.submit(submit);
  const root = fixture.nodes["#catalogue-check-result"], more = fixture.nodes["#catalogue-check-more"];
  assert.equal(root.children.length, 20);
  assert.equal(more.hidden, false);
  assert.match(flatten(root), /Checked 2026-11-17 13:00:00\.000 UTC/);
  assert.match(flatten(root), /buy \$90\.00 · ask \$200\.00 · est\. profit \$88\.00/);
  scheduled.shift()();
  await new Promise(setImmediate);
  assert.equal(root.children.length, 20);
  assert.match(flatten(root), /Shoe 0/);
  assert.equal(calls.filter(call => call.url.includes("?after=")).length, 2);
  more.onclick();
  await new Promise(setImmediate);
  assert.equal(root.children.length, 20);
  assert.doesNotMatch(flatten(root), /Shoe 0/);
  assert.match(flatten(root), /Shoe 20/);
  fixture.nodes["#catalogue-check-previous"].onclick();
  await new Promise(setImmediate);
  assert.equal(root.children.length, 20);
  assert.match(flatten(root), /Shoe 0/);
  assert.equal(calls.filter(call => call.options?.method === "POST").length, 1);
});

test("reopening saved bulk results reads only and preserves unavailable values", async () => {
  const fixture = researchFixture(), calls = [], id = "123456789abcdef0123456789abcdef0";
  for (const name of ["catalogue-check-card", "catalogue-check", "catalogue-check-status", "catalogue-check-result", "catalogue-check-more"])
    fixture.nodes[`#${name}`] = new Element("div");
  const previousLocation = globalThis.location;
  globalThis.location = {search:`?catalogue=${id}`};
  try {
    bootResearch({document:fixture.document, send:async (url, options) => {
      calls.push({url, options});
      if (url.endsWith("/capability")) return reply({available:true});
      return reply({request_id:id,status:"needs_review",pages_completed:1,next_after:null,pages:[{
        request:{step:0},finished_at:"2026-11-17T12:00:00Z",page:{status:"unavailable",reason:"No style",
          row:{product:"Unknown",style_code:null,listed_price:null},variants:[]}}]});
    }});
    await new Promise(setImmediate);
    assert.equal(calls.filter(call => call.options?.method === "POST").length, 0);
    assert.match(flatten(fixture.nodes["#catalogue-check-result"]), /FEED listed Unavailable/);
    assert.match(fixture.nodes["#catalogue-check-status"].textContent, /1 with unavailable values shown/);
  } finally { globalThis.location = previousLocation; }
});

test("product link shares the heading and complete counts stay exact", () => {
  const root = new Element("div");
  renderMarket(root, {
    status: "matched", product: {title: "Sample", stockx_url: "https://stockx.com/test-shoe"},
    market: {status: "available", last_90_days: {complete: true, sales_count: 12,
      observed_average_sale_price: "89.00"}, sales: [], monthly_sales: []},
  });
  assert.equal(root.children[0].tag, "h3");
  assert.equal(root.children[0].children[0].href, "https://stockx.com/test-shoe");
  assert.equal(root.children[2].className, "market-highlights");
  assert.equal(root.children[2].children[0].children[1].textContent, "12");
});
