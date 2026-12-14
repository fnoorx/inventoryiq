import test from "node:test";
import assert from "node:assert/strict";
import { bootReconcile, readReconcileResponse } from "../static/reconcile.mjs";

const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const result = () => ({
  read_only: true, scope: "isolated_test", source: "copied_snapshots", needs_review: true,
  truncated: false, changed_units: 1, change_count: 1, holds_cleared: 0, unblocked_units: 0,
  issue_counts: Object.fromEntries(["blocked", "blank_text_cells", "unreadable_cells", "pending_skipped", "missing_ids",
    "malformed_ids", "duplicate_ids", "unknown_ids", "missing_from_sheet", "missing_cost_units", "different_shoe",
    "identity_held", "conflicts", "floor_override_column_missing"].map(key => [key, 0])),
  changes: [{ inventory_id: "INV-000001", field: "total_cost", old_value: null, new_value: "113.00" }],
});
class Element {
  constructor() { this.children = []; this.handlers = new Map(); this.textContent = ""; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
}
function fixture(send) {
  const nodes = new Map();
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  return { get, app: bootReconcile({ document: { querySelector: get, createElement: () => new Element() }, fetch: send }) };
}

test("explicit click fetches read-only preview and preserves missing money", async () => {
  const calls = [];
  const view = fixture(async (...args) => { calls.push(args); return reply(result()); });
  assert.equal(calls.length, 0);
  await view.app.refresh();
  assert.equal(calls[0][0], "/api/operations/reconcile-preview");
  assert.equal(calls[0][1].method, "GET");
  assert.equal(calls[0][1].headers["X-Scan-Request"], "1");
  assert.match(view.get("#reconcile-changes").children[0].children[1].textContent, /Missing \/ empty → After: 113.00/);
  assert.match(view.get("#reconcile-status").textContent, /No records changed/);
});

test("rejects wrong scope, writes, unsafe values, invalid IDs and oversized output", async () => {
  const invalid = [
    { ...result(), scope: "production" }, { ...result(), read_only: false },
    { ...result(), changes: [{ ...result().changes[0], new_value: "<img onerror=SECRET>" }] },
    { ...result(), changes: [{ ...result().changes[0], inventory_id: "INV-000000" }] },
    { ...result(), changes: Array(201).fill(result().changes[0]) },
  ];
  for (const body of invalid) await assert.rejects(readReconcileResponse(reply(body)), /Invalid/);
});

test("error clears earlier differences and never exposes raw errors", async () => {
  let fail = false;
  const view = fixture(async () => { if (fail) throw new Error("SECRET-TOKEN"); return reply(result()); });
  await view.app.refresh();
  fail = true;
  await view.app.refresh();
  assert.equal(view.get("#reconcile-changes").children.length, 0);
  assert.doesNotMatch(view.get("#reconcile-status").textContent, /SECRET/);
  assert.equal(view.get("#reconcile-refresh").disabled, false);
});

test("inventory text diff is useful and HTML is always rendered as text", async () => {
  const data = result();
  data.changes = [{ inventory_id: "INV-000001", field: "product_name", old_value: "TEST SHOE", new_value: "<img onerror=alert(1)>" }];
  const view = fixture(async () => reply(data));
  await view.app.refresh();
  assert.equal(view.get("#reconcile-changes").children[0].children[1].textContent,
    "Before: TEST SHOE → After: <img onerror=alert(1)>");
});

test("truncation and uncertainty counts remain visible", async () => {
  const data = result(); data.truncated = true; data.change_count = 250; data.issue_counts.duplicate_ids = 2;
  const view = fixture(async () => reply(data));
  await view.app.refresh();
  assert.match(view.get("#reconcile-status").textContent, /250 proposed.*first 200/);
  assert.equal(view.get("#reconcile-issues").children[0].textContent, "Duplicate IDs: 2");
});

test("late response cannot replace newer snapshot result", async () => {
  let resolve;
  let calls = 0;
  const view = fixture(() => ++calls === 1 ? new Promise(done => { resolve = done; }) : Promise.resolve(reply(result())));
  const first = view.app.refresh();
  await view.app.refresh();
  const current = view.get("#reconcile-changes").children[0];
  resolve(reply({ ...result(), changes: [] }));
  await first;
  assert.equal(view.get("#reconcile-changes").children[0], current);
});
