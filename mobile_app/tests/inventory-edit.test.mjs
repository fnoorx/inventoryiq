import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { bootInventoryEdit } from "../static/inventory-edit.mjs";

class Element {
  constructor() { this.value = ""; this.hidden = true; this.disabled = false; this.children = []; this.handlers = new Map(); this.classList = { toggle() {} }; this.name = ""; }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  emit(name) { return this.handlers.get(name)?.({ preventDefault() {} }); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  querySelector(selector) { const name = selector.match(/\[name="([^"]+)"\]/)?.[1]; return this.children.find(child => child.children?.[1]?.name === name)?.children[1]; }
}
const json = body => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
const missing = () => new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
const unit = { product_name: "Original", style_code: "S-1", size: "9W", location: "S1", total_cost: "10.50", purchase_date: "10/31/2026" };
const maps = { ...unit };
const fixture = (send, storage = new Map()) => {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  const sessionStorage = { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) };
  const app = bootInventoryEdit({ document: { querySelector: get, createElement: () => new Element() }, fetch: send,
    location: { pathname: "/stock/INV-000001" }, sessionStorage, uuid: () => "a".repeat(32) });
  return { app, get, storage };
};
const config = { enabled: true, scope: "isolated_test", csrf_token: "csrf", fields: Object.keys(maps) };
const flush = () => new Promise(resolve => setImmediate(resolve));

test("edit is hidden until configured and makes no requests that write before explicit confirmation", async () => {
  const calls = [];
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } });
    if (url.endsWith("/review")) {
      const changes = JSON.parse(options.body).changes;
      return json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps, after: { ...maps, ...changes }, warnings: ["Catalog match will be cleared."], review_token: "review-token", expires_in_seconds: 60 });
    }
    throw new Error("Unexpected write");
  });
  await flush();
  assert.equal(view.get("#inventory-edit").hidden, true, "no edit panel until Edit is pressed");
  assert.equal(view.get("#edit-start").hidden, false);
  assert.equal(calls.length, 1);
  await view.get("#edit-start").emit("click"); await flush();
  assert.equal(calls.length, 2);
  assert.equal(view.get("#inventory-edit").hidden, false, "the panel opens with the form");
  const date = view.get("#edit-fields").querySelector('[name="purchase_date"]');
  assert.equal(date.type, "date"); assert.equal(date.value, "2026-10-31");
  date.value = "2026-11-01";
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "Changed";
  view.get("#edit-fields").emit("input");
  await view.get("#edit-form").emit("submit"); await flush();
  assert.equal(calls.length, 3);
  assert.deepEqual(JSON.parse(calls[2].options.body).changes, { product_name: "Changed", purchase_date: "2026-11-01" });
  assert.equal(view.get("#edit-review").hidden, false);
  assert.equal(view.get("#edit-warnings").children[0].textContent, "Catalog match will be cleared.");
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "Changed again";
  view.get("#edit-fields").emit("input");
  assert.equal(view.get("#edit-review").hidden, true, "typing clears an old review");
  await view.get("#edit-form").emit("submit"); await flush();
  assert.equal(calls.length, 4);
  assert.deepEqual(JSON.parse(calls[3].options.body).changes, { product_name: "Changed again", purchase_date: "2026-11-01" });
  assert.match(view.get("#edit-differences").children[0].children[1].textContent, /Before: Original.*After: Changed/);
  assert.equal(view.get("#edit-review").hidden, false);
  assert.equal(calls[3].options.headers["X-CSRF-Token"], "csrf");
  assert.ok(calls.every(call => call.options.headers["X-Scan-Request"] === "1"), "all requests include the app request header");
  assert.ok(calls.every(call => call.options.signal instanceof AbortSignal), "every request has a timeout-capable signal");
  await view.get("#edit-review-cancel").emit("click"); await view.get("#edit-cancel").emit("click"); await flush();
  assert.equal(view.get("#inventory-edit").hidden, true, "cancelling closes the edit panel");
  assert.equal(calls.length, 4, "cancel sends nothing");
});

test("confirm is explicit, persists its request, and exposes undo only after verified save", async () => {
  const calls = [];
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } });
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps, after: { ...maps, product_name: "Changed" }, review_token: "review-token", expires_in_seconds: 60 });
    if (url.endsWith("/confirm")) return json({ inventory_id: "INV-000001", request_id: "a".repeat(32), changes: { product_name: "Changed" }, before: maps, after: { ...maps, product_name: "Changed" }, mirror_state: "pending" });
    throw new Error("Unexpected request");
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "Changed";
  await view.get("#edit-form").emit("submit"); await flush();
  assert.equal(calls.some(call => call.url.endsWith("/confirm")), false);
  await view.get("#edit-confirm").emit("click"); await flush();
  assert.equal(calls.filter(call => call.url.endsWith("/confirm")).length, 1);
  assert.equal(view.get("#edit-undo").hidden, false);
  assert.match(view.get("#edit-status").textContent, /Edit saved/);
});

test("uncertain save uses status check then explicit fresh review with the same request ID", async () => {
  const calls = []; let confirmCalls = 0;
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } });
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps, after: { ...maps, product_name: "Changed" }, review_token: "review-token", expires_in_seconds: 60 });
    if (url.includes("/requests/")) return missing();
    if (url.endsWith("/confirm")) {
      if (++confirmCalls === 1) throw new Error("network lost");
      const body = JSON.parse(options.body);
      return json({ inventory_id: body.inventory_id, request_id: body.request_id, changes: body.changes, before: maps, after: { ...maps, product_name: "Changed" }, mirror_state: "pending" });
    }
    throw new Error("Unexpected request");
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "Changed";
  await view.get("#edit-form").emit("submit"); await flush(); await view.get("#edit-confirm").emit("click"); await flush();
  const firstBody = JSON.parse(calls.filter(call => call.url.endsWith("/confirm"))[0].options.body);
  await view.get("#edit-check").emit("click"); await flush();
  assert.equal(confirmCalls, 1, "checking a missing request never posts a save");
  await view.get("#edit-fresh-review").emit("click"); await flush();
  assert.equal(confirmCalls, 1, "fresh review never posts a save");
  await view.get("#edit-confirm").emit("click"); await flush();
  const bodies = calls.filter(call => call.url.endsWith("/confirm")).map(call => JSON.parse(call.options.body));
  assert.equal(bodies[1].request_id, firstBody.request_id);
  assert.deepEqual(bodies[1].changes, firstBody.changes);
  assert.equal(view.get("#edit-undo").hidden, false);
});

test("untrusted product text is rendered as text and disabled configuration stays hidden", async () => {
  const hidden = fixture(async () => json({ ...config, enabled: false }));
  await flush(); assert.equal(hidden.get("#inventory-edit").hidden, true);
  const view = fixture(async url => url.endsWith("/config") ? json(config)
    : url.startsWith("/api/stock/") ? json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } })
      : json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps, after: { ...maps, product_name: "<img src=x onerror=alert(1)>" }, review_token: "token", expires_in_seconds: 60 }));
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "<img src=x onerror=alert(1)>";
  await view.get("#edit-form").emit("submit"); await flush();
  const output = view.get("#edit-differences").children[0].children[1].textContent;
  assert.match(output, /<img/); assert.equal(view.get("#edit-differences").children[0].children[1].innerHTML, undefined);
});

test("undo is reviewed before confirmation and an uncertain undo reuses its ID", async () => {
  const calls = []; let undoCalls = 0;
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } });
    if (url.endsWith("/review") && !url.includes("/undo/")) return json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps,
      after: { ...maps, product_name: "Changed" }, review_token: "edit-token", expires_in_seconds: 60 });
    if (url.endsWith("/confirm") && !url.includes("/undo/")) return json({ inventory_id: "INV-000001", request_id: "a".repeat(32), changes: { product_name: "Changed" }, before: maps,
      after: { ...maps, product_name: "Changed" }, mirror_state: "pending" });
    if (url.endsWith("/undo/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", before: { ...maps, product_name: "Changed" },
      after: maps, review_token: "undo-token", expires_in_seconds: 60 });
    if (url.includes("/requests/")) return missing();
    if (url.endsWith("/undo/confirm")) {
      if (++undoCalls === 1) throw new Error("network lost");
      return json({ inventory_id: "INV-000001", original_request_id: "a".repeat(32), request_id: "a".repeat(32), before: maps, after: maps, mirror_state: "pending" });
    }
    throw new Error("Unexpected request");
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  view.get("#edit-fields").querySelector('[name="product_name"]').value = "Changed";
  await view.get("#edit-form").emit("submit"); await flush(); await view.get("#edit-confirm").emit("click"); await flush();
  await view.get("#undo-start").emit("click"); await flush();
  assert.equal(view.get("#undo-review").hidden, false);
  assert.equal(calls.some(call => call.url.endsWith("/undo/confirm")), false);
  await view.get("#undo-confirm").emit("click"); await flush();
  const first = JSON.parse(calls.find(call => call.url.endsWith("/undo/confirm")).options.body);
  await view.get("#undo-check").emit("click"); await flush();
  assert.equal(undoCalls, 1, "checking a missing undo never posts a write");
  await view.get("#undo-start").emit("click"); await flush();
  await view.get("#undo-confirm").emit("click"); await flush();
  const undoBodies = calls.filter(call => call.url.endsWith("/undo/confirm")).map(call => JSON.parse(call.options.body));
  assert.equal(undoBodies[1].undo_request_id, first.undo_request_id);
  assert.equal(undoBodies[1].request_id, first.request_id);
  assert.equal(first.review_token, "undo-token");
  assert.match(view.get("#edit-status").textContent, /Undo saved\. Sheet update pending/);
});

test("reload offers explicit request lookup and finalizes a verified saved request", async () => {
  const id = "b".repeat(32), storage = new Map([["inventory-edit-v1:INV-000001", JSON.stringify({ inventoryId: "INV-000001",
    scope: "isolated_test", pendingSave: { requestId: id, reviewToken: "old-token", changes: { product_name: "Changed" } } })]]);
  const calls = [];
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.endsWith(`/requests/${id}`)) return json({ operation: "edit", request_id: id, inventory_id: "INV-000001",
      changes: { product_name: "Changed" }, before: maps, after: { ...maps, product_name: "Changed" }, mirror_state: "synced" });
    throw new Error(`Unexpected request ${url}`);
  }, storage);
  await flush();
  assert.equal(view.get("#edit-start").disabled, true);
  assert.equal(view.get("#edit-check").hidden, false);
  assert.equal(calls.some(call => call.url.endsWith("/confirm")), false);
  await view.get("#edit-check").emit("click"); await flush();
  assert.equal(view.get("#edit-undo").hidden, false);
  assert.match(view.get("#edit-status").textContent, /^Saved/);
  assert.equal(calls.filter(call => call.url.endsWith("/requests/" + id))[0].options.headers["X-Scan-Request"], "1");
  assert.equal(calls.some(call => call.url.endsWith("/confirm")), false);
});

test("HTML exposes live recovery controls without obsolete retry buttons", async () => {
  const html = await readFile(new URL("../static/inventory-detail.html", import.meta.url), "utf8");
  // Edit sits above the details; its panel opens directly below the button and has no heading.
  assert.match(html, /<button id="edit-start"[^>]*aria-label="Edit pair"[^>]*hidden>✎<\/button>\s*<section id="inventory-edit"[^>]*hidden>/);
  assert.ok(html.indexOf('id="inventory-edit"') < html.indexOf('id="unit-heading"'));
  assert.doesNotMatch(html, /Edit this inventory unit/);
  assert.match(html, /<form id="edit-form"[^>]*hidden>/);
  assert.ok(html.indexOf('id="lifecycle-action"') > html.indexOf('id="inventory-edit"'));
  assert.match(html, /id="edit-check"/);
  assert.match(html, /id="edit-fresh-review"/);
  assert.match(html, /id="undo-check"/);
  assert.doesNotMatch(html, /id="(?:edit|undo)-retry"/);
});

const saleUnit = { ...unit, status: "Inventory", sale_date: "", payout: "", platform: "", order_number: "" };
const saleConfig = { ...config, fields: Object.keys(saleUnit), statuses: ["Pending", "Inventory", "Consigned", "On Hold", "Personal", "Sold"] };
const fieldLabel = (view, name) => view.get("#edit-fields").children.find(label => label.children[1].name === name);

test("status selector reveals required sale fields only for Sold and sends them for review", async () => {
  const calls = [];
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(saleConfig);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...saleUnit } });
    if (url.endsWith("/review")) {
      const changes = JSON.parse(options.body).changes;
      return json({ scope: "isolated_test", inventory_id: "INV-000001", before: saleUnit, after: { ...saleUnit, ...changes },
        profit: { before: null, after: "139.50" }, unsafe_ask: null, requires_acknowledgement: false,
        review_token: "token", expires_in_seconds: 60 });
    }
    throw new Error(`Unexpected request ${url}`);
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  const status = view.get("#edit-fields").querySelector('[name="status"]');
  assert.deepEqual(status.children.map(option => option.textContent), saleConfig.statuses);
  assert.equal(status.value, "Inventory");
  for (const name of ["sale_date", "payout", "platform", "order_number"]) assert.equal(fieldLabel(view, name).hidden, true);
  assert.equal(view.get("#edit-fields").querySelector('[name="sale_date"]').type, "date");
  status.value = "Sold"; view.get("#edit-fields").emit("change");
  for (const name of ["sale_date", "payout", "platform", "order_number"]) assert.equal(fieldLabel(view, name).hidden, false);
  view.get("#edit-fields").querySelector('[name="sale_date"]').value = "2026-11-15";
  view.get("#edit-fields").querySelector('[name="payout"]').value = "150.00";
  view.get("#edit-fields").querySelector('[name="platform"]').value = "Private";
  await view.get("#edit-form").emit("submit"); await flush();
  assert.deepEqual(JSON.parse(calls.at(-1).options.body).changes,
    { status: "Sold", sale_date: "2026-11-15", payout: "150.00", platform: "Private" });
  assert.equal(view.get("#edit-profit").textContent, "Profit: unknown → CAD 139.50");
  assert.equal(view.get("#edit-unsafe").hidden, true);
  status.value = "Personal"; view.get("#edit-fields").emit("change");
  assert.equal(view.get("#edit-review").hidden, true, "changing status clears the old review");
  view.get("#edit-fields").querySelector('[name="location"]').value = "Shelf B";
  await view.get("#edit-form").emit("submit"); await flush();
  assert.deepEqual(JSON.parse(calls.at(-1).options.body).changes, { status: "Personal", location: "Shelf B" },
    "hidden sale fields are never sent");
});

test("unsafe ask needs the Save anyway checkbox and sends explicit acknowledgement", async () => {
  const calls = [];
  const reason = "Floor CAD 150.00 needs an ask of CAD 176.00, above the current ask CAD 140.00.";
  const view = fixture(async (url, options = {}) => {
    calls.push({ url, options });
    if (url.endsWith("/config")) return json(config);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...unit } });
    if (url.endsWith("/review")) return json({ scope: "isolated_test", inventory_id: "INV-000001", before: maps,
      after: { ...maps, total_cost: "150.00" }, profit: { before: null, after: null }, unsafe_ask: reason,
      requires_acknowledgement: true, review_token: "token", expires_in_seconds: 60 });
    if (url.endsWith("/confirm")) { const body = JSON.parse(options.body); return json({ inventory_id: "INV-000001", request_id: body.request_id,
      changes: body.changes, before: maps, after: { ...maps, total_cost: "150.00" }, mirror_state: "pending" }); }
    throw new Error(`Unexpected request ${url}`);
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  view.get("#edit-fields").querySelector('[name="total_cost"]').value = "150.00";
  await view.get("#edit-form").emit("submit"); await flush();
  assert.equal(view.get("#edit-unsafe").hidden, false);
  assert.equal(view.get("#edit-unsafe-reason").textContent, reason);
  assert.equal(view.get("#edit-confirm").disabled, true);
  assert.equal(view.get("#edit-profit").textContent, "Profit: unknown", "missing payout is unknown, never 0");
  await view.get("#edit-confirm").emit("click"); await flush();
  assert.equal(calls.some(call => call.url.endsWith("/confirm")), false, "no save without Save anyway");
  view.get("#edit-unsafe-ack").checked = true; view.get("#edit-unsafe-ack").emit("change");
  assert.equal(view.get("#edit-confirm").disabled, false);
  await view.get("#edit-confirm").emit("click"); await flush();
  const body = JSON.parse(calls.find(call => call.url.endsWith("/confirm")).options.body);
  assert.equal(body.acknowledge_unsafe_ask, true);
  assert.match(view.get("#edit-status").textContent, /Edit saved/);
});

test("blocked corrections show the short server reason and invalid profit reviews are refused", async () => {
  let reply = () => new Response(JSON.stringify({ error: "Shipped — record a return first." }), { status: 409, headers: { "Content-Type": "application/json" } });
  const view = fixture(async url => {
    if (url.endsWith("/config")) return json(saleConfig);
    if (url.startsWith("/api/stock/")) return json({ read_only: true, unit: { inventory_id: "INV-000001", ...saleUnit, status: "Sold" } });
    if (url.endsWith("/review")) return reply();
    throw new Error(`Unexpected request ${url}`);
  });
  await flush(); await view.get("#edit-start").emit("click"); await flush();
  assert.equal(fieldLabel(view, "payout").hidden, false);
  assert.equal(fieldLabel(view, "order_number").hidden, true, "existing sales do not edit the order number");
  view.get("#edit-fields").querySelector('[name="status"]').value = "Inventory";
  view.get("#edit-fields").emit("change");
  await view.get("#edit-form").emit("submit"); await flush();
  assert.equal(view.get("#edit-status").textContent, "Shipped — record a return first.");
  assert.equal(view.get("#edit-review").hidden, true);
  reply = () => json({ scope: "isolated_test", inventory_id: "INV-000001", before: saleUnit, after: saleUnit,
    profit: { before: 0, after: "1.00" }, review_token: "token", expires_in_seconds: 60 });
  await view.get("#edit-form").emit("submit"); await flush();
  assert.match(view.get("#edit-status").textContent, /Invalid profit/);
  assert.equal(view.get("#edit-review").hidden, true);
});
