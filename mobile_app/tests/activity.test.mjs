import test from "node:test";
import assert from "node:assert/strict";
import { activityActionPath, bootActivity, inventoryPath, readActivityResponse } from "../static/activity.mjs";
import { bootAttention } from "../static/attention.mjs";

class Element {
  constructor() {
    this.children = []; this.hidden = false; this.handlers = new Map(); this.textContent = ""; this.attributes = {};
    this.className = ""; this.classList = { add() {}, remove() {} };
  }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  click() { return this.handlers.get("click")?.(); }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
}

const response = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});
const event = (id, patch = {}) => ({
  id, kind: "inventory_sync", status: "completed", severity: "info", title: "Inventory sync completed",
  summary: "No changes", detail: null, occurred_at: "2026-11-14T12:00:00Z",
  action_url: null, read_at: null, ...patch,
});
const counts = (patch = {}) => ({ attention_count: 0, routine_count: 0, review_enabled: false, ...patch });
const flush = () => new Promise(resolve => setImmediate(resolve));
// The attention endpoint is routed separately so list-call assertions stay readable.
function fixture(listReply, { attention = counts(), search = "", onReview } = {}) {
  const nodes = new Map(), lists = [], reviews = [];
  const get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const send = async (url, options = {}) => {
    if (url === "/api/activity/attention") return response(attention);
    if (url.includes("/review")) { reviews.push({ url, options }); return onReview ? onReview() : response({ reviewed_at: "now" }); }
    lists.push(url);
    return listReply(url, lists.length);
  };
  const app = bootActivity({ document: { querySelector: get, createElement: () => new Element() }, fetch: send, search });
  return { app, get, lists, reviews };
}
const drillOf = row => row.children.find(child => child.className === "activity-drill");
const hasClass = (node, name) => String(node.className).split(" ").includes(name);

test("unconfigured activity is distinct from a successfully empty history", async () => {
  const unavailable = fixture(async () => response({ error: "Activity history is not configured on this server." }, 503));
  await flush();
  assert.match(unavailable.get("#activity-status").textContent, /not configured/);
  assert.equal(unavailable.get("#activity-empty").hidden, true);
  assert.equal(unavailable.get("#activity-list").children.length, 0);

  const empty = fixture(async () => response({ events: [], next_after: null }));
  await flush();
  // One empty-history message only: the status line says it.
  assert.equal(empty.get("#activity-empty").hidden, true);
  assert.match(empty.get("#activity-status").textContent, /No recorded activity/);
});

test("older activity paginates by ID and untrusted fields remain text", async () => {
  const view = fixture(async (url, call) => call === 1
    ? response({ events: [event(9, { title: "<img onerror=alert(1)>", action_url: "https://evil.test" })], next_after: 9 })
    : response({ events: [event(9), event(8, { severity: "warning", summary: "Review this pair", action_url: "/stock?query=INV-000008" })], next_after: null }));
  await flush();
  const first = view.get("#activity-list").children[0];
  assert.equal(first.children[0].children[0].textContent, "<img onerror=alert(1)>");
  assert.equal(drillOf(first), undefined); // No detail and no external link, so nothing to expand.
  assert.equal(view.get("#activity-more").hidden, false);
  await view.app.refresh(true);
  assert.match(view.lists[1], /after=9/);
  assert.equal(view.get("#activity-list").children.length, 2);
  const link = drillOf(view.get("#activity-list").children[1]).children.find(child => child.href);
  assert.equal(link.href, "/stock?query=INV-000008");
  assert.equal(view.get("#activity-more").hidden, true);
});

test("unsafe event links and malformed replies are rejected", async () => {
  for (const path of ["javascript:alert(1)", "//evil.test", "/\\evil.test", "/\nstock"]) {
    assert.equal(activityActionPath(path), null);
  }
  assert.equal(activityActionPath("/stock?query=INV-1"), "/stock?query=INV-1");
  assert.equal(inventoryPath("INV-000123"), "/stock/INV-000123");
  assert.equal(inventoryPath("INV-0001"), null);
  assert.equal(inventoryPath("../INV-000123"), null);
  await assert.rejects(readActivityResponse(response({ events: [event(0)], next_after: null })), /Unavailable/);
  await assert.rejects(readActivityResponse(response({ events: [event(1, { inventory_ids: [5] })], next_after: null })), /Unavailable/);
  await assert.rejects(readActivityResponse(new Response("<html>login</html>", { status: 200 })), /Unavailable/);
  await assert.rejects(readActivityResponse(response({}, 401)), /Signed out/);
});

test("late responses do not replace refreshed activity", async () => {
  let resolveFirst;
  const view = fixture((url, call) => call === 1
    ? new Promise(resolve => { resolveFirst = resolve; })
    : response({ events: [event(11, { title: "Newer result" })], next_after: null }));
  await flush(); // The boot refresh is now waiting on the first list call.
  await view.app.refresh();
  resolveFirst(response({ events: [event(10, { title: "Old result" })], next_after: null }));
  await flush();
  assert.equal(view.get("#activity-list").children[0].children[0].children[0].textContent, "Newer result");
});

test("failed refresh preserves the last history and its older-page cursor", async () => {
  const view = fixture(async (url, call) => {
    if (call === 2) throw new Error("Temporary network failure");
    return response({ events: [event(call === 1 ? 9 : 8)], next_after: call === 1 ? 9 : null });
  });
  await flush();
  const row = view.get("#activity-list").children[0];
  await view.app.refresh();
  assert.equal(view.get("#activity-list").children[0], row);
  assert.equal(view.get("#activity-more").hidden, false);
  await view.app.refresh(true);
  assert.match(view.lists[2], /after=9/);
  assert.equal(view.get("#activity-list").children.length, 2);
});

test("routine events stay hidden by default and the toggle asks the server for them", async () => {
  const view = fixture(async () => response({ events: [], next_after: null }), { attention: counts({ routine_count: 4 }) });
  await flush();
  assert.match(view.lists[0], /view=all/);
  assert.match(view.lists[0], /routine=0/);
  assert.match(view.get("#activity-status").textContent, /Only routine updates/);
  assert.equal(view.get("#activity-routine-count").textContent, "4");
  assert.equal(view.get("#activity-routine-toggle").attributes["aria-pressed"], "false");
  await view.get("#activity-routine-toggle").click();
  await flush();
  assert.match(view.lists[1], /routine=1/);
  assert.equal(view.get("#activity-routine-toggle").attributes["aria-pressed"], "true");
});

test("attention view comes from the link, hides the routine toggle and shows counts", async () => {
  const view = fixture(async () => response({ events: [], next_after: null }),
    { search: "?view=attention", attention: counts({ attention_count: 2, routine_count: 9 }) });
  await flush();
  assert.match(view.lists[0], /view=attention/);
  assert.doesNotMatch(view.lists[0], /routine=/);
  assert.equal(view.get("#activity-routine-toggle").hidden, true);
  assert.equal(view.get("#activity-attention-count").textContent, "2");
  assert.equal(view.get("#activity-view-attention").attributes["aria-pressed"], "true");
  assert.match(view.get("#activity-status").textContent, /Nothing needs your attention/);
  await view.get("#activity-view-all").click();
  await flush();
  assert.match(view.lists[1], /view=all/);
});

test("an exact Activity alert shows a saved status and one direct action before the details", async () => {
  const view = fixture(async () => response({ events: [event(42, {
    status: "needs_review", needs_attention: true,
    attention_action: { label: "Review Sheet retry", path: "/receiving?retry=INV-000123", status: "Pair received. Sheet update pending.", requires_resolution: true },
    action_url: "/stock/INV-000123", detail: "Original receipt message.",
  })], next_after: null }), { search: "?event=42", attention: counts({ review_enabled: true, csrf_token: "tok" }) });
  await flush();
  assert.equal(view.lists[0], "/api/activity?event=42");
  const row = view.get("#activity-list").children[0];
  assert.equal(row.children.find(child => hasClass(child, "activity-saved-state")).textContent, "Pair received. Sheet update pending.");
  assert.equal(row.children.find(child => hasClass(child, "activity-primary-action")).href, "/receiving?retry=INV-000123&from=attention");
  assert.equal(drillOf(row).hidden, true);
  assert.equal(drillOf(row).children.some(child => hasClass(child, "activity-review")), false);
  await view.get("#activity-view-all").click();
  await flush();
  assert.match(view.lists[1], /view=all/);
});

test("expanding shows safe drill-down text, inventory links and the next step", async () => {
  const failed = event(7, {
    kind: "sale.sheet_mirror", status: "needs_review", severity: "warning", title: "Sheet mirror needs review",
    summary: "One sale is waiting.", detail: "Pairs: 2\nINV-000012", needs_attention: true, read_at: null,
    detail_lines: ["Pairs: 2", "<b>INV-000012</b>"], inventory_ids: ["INV-000012", "../bad", "INV-1"],
    next_step: "Open the listed items.",
  });
  const view = fixture(async () => response({ events: [failed], next_after: null }));
  await flush();
  const row = view.get("#activity-list").children[0];
  const toggle = row.children.find(child => hasClass(child, "activity-toggle"));
  const drill = drillOf(row);
  assert.equal(drill.hidden, true);
  assert.equal(toggle.attributes["aria-expanded"], "false");
  toggle.click();
  assert.equal(drill.hidden, false);
  assert.equal(toggle.attributes["aria-expanded"], "true");
  const lines = drill.children[0].children.map(child => child.textContent);
  assert.deepEqual(lines, ["Pairs: 2", "<b>INV-000012</b>"]);
  const links = drill.children[2].children;
  assert.deepEqual(links.map(link => link.href), ["/stock/INV-000012"]); // Malformed IDs are dropped.
  assert.equal(drill.children[3].textContent, "Next step: Open the listed items.");
  assert.equal(row.children[1].textContent, "Needs attention");
});

test("mark reviewed posts with the CSRF token, then refreshes durable state", async () => {
  const pending = event(5, { status: "failed", severity: "error", title: "Job failed", needs_attention: true, next_step: "Check Operations." });
  const done = { ...pending, needs_attention: false, read_at: "2026-11-15T00:00:00.000+00:00" };
  let reviewed = false;
  const view = fixture(async () => response({ events: [reviewed ? done : pending], next_after: null }), {
    attention: counts({ attention_count: 1, review_enabled: true, csrf_token: "tok" }),
    onReview: () => { reviewed = true; return response({ id: 5, reviewed_at: "x", already_reviewed: false }); },
  });
  await flush();
  const button = drillOf(view.get("#activity-list").children[0]).children.find(child => hasClass(child, "activity-review"));
  assert.ok(button);
  await button.click();
  await flush();
  assert.equal(view.reviews.length, 1);
  assert.match(view.reviews[0].url, /\/api\/activity\/5\/review$/);
  assert.equal(view.reviews[0].options.method, "POST");
  assert.equal(view.reviews[0].options.headers["X-CSRF-Token"], "tok");
  assert.equal(view.reviews[0].options.headers["X-Scan-Request"], "1");
  assert.match(view.get("#activity-status").textContent, /Marked reviewed/);
  const row = view.get("#activity-list").children[0];
  assert.equal(row.children[1].textContent, "Reviewed");
  assert.equal(drillOf(row).children.some(child => hasClass(child, "activity-review")), false);
});

test("review is not offered without server enablement and failures keep the item", async () => {
  const pending = event(5, { status: "failed", severity: "error", title: "Job failed", needs_attention: true, next_step: "Check." });
  const readOnly = fixture(async () => response({ events: [pending], next_after: null }));
  await flush();
  assert.equal(drillOf(readOnly.get("#activity-list").children[0]).children.some(c => hasClass(c, "activity-review")), false);

  const failing = fixture(async () => response({ events: [pending], next_after: null }), {
    attention: counts({ attention_count: 1, review_enabled: true, csrf_token: "tok" }),
    onReview: () => response({ error: "Reload Activity before reviewing an item." }, 403),
  });
  await flush();
  const button = drillOf(failing.get("#activity-list").children[0]).children.find(child => hasClass(child, "activity-review"));
  await button.click();
  await flush();
  assert.match(failing.get("#activity-status").textContent, /Reload Activity/);
  assert.equal(button.disabled, false);
  assert.equal(failing.get("#activity-list").children.length, 1);
});

test("scanner badge shows only a real positive count", async () => {
  const run = async reply => {
    const nodes = { "#attention-link": new Element(), "#attention-count": new Element() };
    nodes["#attention-link"].hidden = true;
    const count = await bootAttention({ document: { querySelector: key => nodes[key] }, fetch: async () => reply });
    return { count, link: nodes["#attention-link"], badge: nodes["#attention-count"] };
  };
  const some = await run(response(counts({ attention_count: 3 })));
  assert.equal(some.count, 3); assert.equal(some.link.hidden, false); assert.equal(some.badge.textContent, "3");
  const many = await run(response(counts({ attention_count: 250 })));
  assert.equal(many.badge.textContent, "99+");
  const none = await run(response(counts()));
  assert.equal(none.link.hidden, true);
  const broken = await run(response({ error: "not configured" }, 503));
  assert.equal(broken.count, null); assert.equal(broken.link.hidden, true);
  const html = await run(new Response("<html>", { status: 200 }));
  assert.equal(html.link.hidden, true);
});
