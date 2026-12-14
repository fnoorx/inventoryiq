// The reused isolated controls echo the server's business scope unchanged.
import test from "node:test";
import assert from "node:assert/strict";
import { bootManualOrderSync } from "../static/manual-order-sync.mjs";
import { bootSheetRetry } from "../static/sheet-retry.mjs";
import { bootListingLinks } from "../static/listing-links.mjs";
import { bootReconcileApply } from "../static/reconcile-apply.mjs";

class Element {
  constructor() {
    this.value = ""; this.textContent = ""; this.hidden = true; this.disabled = false;
    this.children = []; this.handlers = new Map(); this.classList = { toggle() {} };
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  replaceChildren(...items) { this.children = items; }
  append(...items) { this.children.push(...items); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const flush = () => new Promise(resolve => setImmediate(resolve));
const csrf = "a".repeat(43);
const uuid = "11111111-1111-4111-8111-111111111111";
const request = uuid.replaceAll("-", "");

function dom() {
  const nodes = new Map();
  const get = selector => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector); };
  return { get, document: { querySelector: get, createElement: () => new Element() } };
}
function storage() {
  const memory = new Map();
  return { memory, api: { getItem: key => memory.get(key) || null, setItem: (key, value) => memory.set(key, value),
    removeItem: key => memory.delete(key) } };
}

test("business order sync sends business scope", async () => {
  const calls = [], view = dom(), saved = storage();
  const app = bootManualOrderSync({ document: view.document, storage: saved.api, randomUUID: () => uuid,
    fetch: async (...args) => { calls.push(args); return calls.length === 1
      ? reply({ enabled: true, scope: "business", actions: ["inventory_daily", "stockx_orders"], csrf_token: csrf })
      : reply({ request_id: request, status: "running" }, 202); } });
  await flush();
  assert.equal(view.get("#manual-order-sync-controls").hidden, false);
  app.review();
  assert.match(view.get("#manual-orders-review-summary").textContent, /same as !sync/);
  await app.confirm();
  assert.deepEqual(JSON.parse(calls[1][1].body), { scope: "business", request_id: request });
});

test("business Sheet retry review and confirm use business scope", async () => {
  const calls = [], view = dom(), saved = storage();
  const app = bootSheetRetry({ document: view.document, storage: saved.api, randomUUID: () => uuid,
    fetch: async (...args) => {
      calls.push(args);
      if (calls.length === 1) return reply({ enabled: true, scope: "business", csrf_token: csrf });
      if (calls.length === 2) return reply({ scope: "business", inventory_id: "INV-000001", sheet_sync_status: "pending",
        sheet_pending_fields: null, review_token: "signed", expires_in_seconds: 600 });
      return reply({ request_id: request, status: "succeeded" }, 202);
    } });
  await flush();
  view.get("#sheet-retry-id").value = "INV-000001";
  await app.review();
  await app.confirm();
  assert.equal(JSON.parse(calls[1][1].body).scope, "business");
  assert.deepEqual(JSON.parse(calls[2][1].body), { scope: "business", inventory_id: "INV-000001",
    request_id: request, review_token: "signed" });
});

test("business listing link review rejects a mismatched scope", async () => {
  const calls = [], view = dom(), saved = storage();
  await bootListingLinks({ document: view.document, storage: saved.api, randomUUID: () => uuid,
    fetch: async (...args) => {
      calls.push(args);
      if (calls.length === 1) return reply({ enabled: true, scope: "business", csrf_token: csrf, automatic: true });
      return reply({ scope: "isolated_test", inventory_id: "INV-000001", listing_id: "L-1", review_token: "s",
        expires_in_seconds: 600, changes: [] });
    } });
  view.get("#listing-links-inventory").value = "INV-000001";
  view.get("#listing-links-listing").value = "L-1";
  await view.get("#listing-links-review").handlers.get("click")();
  assert.equal(JSON.parse(calls[1][1].body).scope, "business");
  assert.equal(view.get("#listing-links-confirm").hidden, true);
});

test("business reconcile can confirm with reported issue rows; test scope still cannot", async () => {
  for (const [scope, confirmable] of [["business", true], ["isolated_test", false]]) {
    const calls = [], view = dom();
    const app = bootReconcileApply({ document: view.document, storage: null, crypto: { randomUUID: () => uuid },
      fetch: async (path, options) => {
        calls.push([path, options]);
        if (path.endsWith("config")) return reply({ enabled: true, scope, csrf_token: "secret" });
        return reply({ scope, eligible: true, review_token: "reviewed", issue_counts: { missing_from_sheet: 2 },
          changes: [{ inventory_id: "INV-000001", field: "product_name", old_value: "A", new_value: "B" }] });
      } });
    await app.reviewCurrent();
    assert.equal(JSON.parse(calls[1][1].body).scope, scope);
    assert.equal(view.get("#apply-confirm").disabled, !confirmable);
    if (confirmable) assert.match(view.get("#apply-status").textContent, /2 rows need review/);
  }
});
