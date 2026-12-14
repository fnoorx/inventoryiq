import test from "node:test";
import assert from "node:assert/strict";
import {
  bootRepricerControls, countsSummary, createRequestIds, decreaseRow, modeChangePanel, newRequestId,
  pauseChangePanel, pauseLine, recheckExplanation, savedModeLine, schedulerLine, validateState,
} from "../static/repricer-controls.mjs";

class Element {
  constructor() { this.children = []; this.handlers = new Map(); this.attributes = {}; this.textContent = ""; this.hidden = false; this.disabled = false; this.className = ""; }
  addEventListener(name, fn) { this.handlers.set(name, fn); }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); }
  click() { return this.handlers.get("click")?.(); }
  walk() { return [this, ...this.children.flatMap(child => child.walk())]; }
  all(text) { return this.walk().filter(node => node.textContent.includes(text)); }
  querySelector(selector) { return this.children.find(node => `[data-run="${node.attributes["data-run"]}"]` === selector); }
  scrollIntoView() { this.scrolled = true; }
}
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); };
const runId = "a".repeat(32);
const token = "t".repeat(43);
const attempt = (over = {}) => ({ run_id: runId, listing_id: "L-1", inventory_id: "INV-000001", current_ask: "120.00", proposed: "110.00",
  live_status: "uncertain", has_operation_id: true, checked_at: null, ...over });
const state = (over = {}) => ({ enabled: true, csrf_token: token, scope: "isolated_test", schedule_mode: "ghost", schedule_version: 3,
  schedule_mode_source: "app", paused: false, pause_source: "app", pause_version: 2, unresolved_attempts: 0, active_blocked: null,
  schedule_times: ["09:00", "21:00"], time_zone: "America/Toronto",
  scheduler: { running: true, owner: "postgres_lock", detail: "ok", repricer_jobs: ["repricer_morning"], next_repricer_at: "2026-11-17T14:00:00+00:00" },
  attempts: [], ...over });
const decrease = (over = {}) => ({ listing_id: "L-9", inventory_id: "INV-000009", current_ask: "150.00", proposed: "140.00", min_ask: "120.00",
  style_code: "ZZ0019-904", size: "10", product_name: "ModelA Low", ...over });

// Scripted server. Each POST path consumes the next queued reply; "network" throws like a lost connection.
function harness({ initial = state(), replies = {}, reload = [], search = "" } = {}) {
  const calls = [], queues = Object.fromEntries(Object.entries(replies).map(([key, list]) => [key, [...list]]));
  const states = [initial, ...reload];
  const send = async (url, options = {}) => {
    calls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (options.method === "GET") return json(states.length > 1 ? states.shift() : states[0]);
    const reply = queues[url]?.shift();
    if (reply === undefined) throw new Error(`Unscripted POST ${url}`);
    if (reply === "network") throw new TypeError("Failed to fetch");
    return json(reply.body, reply.status ?? 200);
  };
  const nodes = new Map(), get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  let counter = 0;
  const crypto = { getRandomValues: bytes => { counter++; bytes.fill(counter); return bytes; } };
  const app = bootRepricerControls({ document: { querySelector: get, createElement: () => new Element() }, fetch: send, crypto, search });
  return { app, get, calls, posts: () => calls.filter(call => call.options.method === "POST") };
}
const CONTROLS = "/api/operations/repricer/controls", REVIEW = "/api/operations/repricer/active/review";
const CONFIRM = "/api/operations/repricer/active/confirm", RECHECK = "/api/operations/repricer/attempts/recheck";
const modeButton = (view, label) => view.get("#rc-mode").children.find(node => node.textContent === label);

test("an Activity check link reveals the saved attempt without sending a check", async () => {
  const other = "b".repeat(32);
  const view = harness({ initial: state({ attempts: [attempt(), attempt({ run_id: other })] }), search: `?check_run=${other}` });
  await flush();
  assert.equal(view.get("#rc-attempts").children[0].scrolled, undefined);
  assert.equal(view.get("#rc-attempts").children[1].scrolled, true);
  assert.deepEqual(view.posts(), []);
});

test("a disabled repricer hides the price checks in Operations", async () => {
  const view = harness({ initial: state({ attempts: [attempt()] }), reload: [{ enabled: false }] });
  await flush();
  assert.equal(view.get("#rc-attempts-wrap").hidden, false);
  await view.app.load();
  assert.equal(view.get("#rc-attempts-wrap").hidden, true);
  assert.deepEqual(view.posts(), []);
});

test("pure formatting: modes, pause source, scheduler, panels, counts and explanations", () => {
  assert.equal(modeChangePanel("ghost", "active").title, "Switch to Active?");
  assert.match(modeChangePanel("ghost", "active").body, /9:00 and 21:00/);
  assert.equal(modeChangePanel("active", "off").body, "No scheduled runs.");
  assert.equal(modeChangePanel("active", "ghost").body, "Reports what it would change; sends nothing.");
  assert.equal(pauseChangePanel(false).body, "Stops all price changes.");
  assert.match(pauseLine(state({ paused: true, pause_source: "legacy_switch" })), /Paused.*repricer stop switch/);
  assert.doesNotMatch(pauseLine(state({ paused: true })), /older saved/);
  assert.match(savedModeLine(state({ schedule_mode_source: "default" })), /Ghost.*default/);
  assert.match(schedulerLine(state().scheduler), /^Scheduler on · next .*Toronto$/);
  assert.equal(schedulerLine({ running: false, detail: "No InventoryIQ job owner runs in this server process." }),
    "Scheduler off.");
  assert.equal(countsSummary({ confirmed: 2, held: 1, failed: 0, unresolved: 3, unattempted: 4 }), "2 verified · 1 held · 0 failed · 3 unresolved · 4 not attempted");
  assert.deepEqual(decreaseRow(decrease()), { id: "INV-000009", href: "/stock/INV-000009",
    product: "ModelA Low · ZZ0019-904 · size 10", floor: "Lowest allowed $120.00" });
  assert.equal(decreaseRow(decrease({ inventory_id: "../x" })).href, null);
  assert.equal(recheckExplanation("old_ask_unchanged").accept.label, "Mark as not applied");
  assert.equal(recheckExplanation("new_ask_seen").accept.label, "Mark as applied");
  assert.equal(recheckExplanation("new_ask_verified").accept, null);
  assert.equal(recheckExplanation("unknown").accept, null);
  assert.deepEqual(validateState({ enabled: false }), { enabled: false });
  assert.throws(() => validateState(state({ schedule_mode: "fast" })), /Unexpected reply/);
  assert.throws(() => validateState(state({ attempts: [attempt({ proposed: 110 })] })), /Unexpected reply/);
});

test("request IDs are 32 lowercase hex, kept for a retry and fresh after clearing", () => {
  let n = 0;
  const crypto = { getRandomValues: bytes => { n++; bytes.fill(n * 7); return bytes; } };
  assert.match(newRequestId(crypto), /^[0-9a-f]{32}$/);
  const ids = createRequestIds(crypto), first = ids.get("a");
  assert.equal(ids.get("a"), first);
  ids.clear("a");
  assert.notEqual(ids.get("a"), first);
});

test("disabled server shows nothing; section appears only when enabled", async () => {
  const off = harness({ initial: { enabled: false } });
  await flush();
  assert.equal(off.get("#repricer-app-controls").hidden, true);
  const on = harness();
  await flush();
  assert.equal(on.get("#repricer-app-controls").hidden, false);
  assert.equal(on.calls[0].options.headers["X-Scan-Request"], "1");
  assert.equal(on.get("#rc-scheduler").textContent.startsWith("Scheduler on"), true);
  assert.deepEqual(on.get("#rc-mode").children.map(node => [node.textContent, node.attributes["aria-pressed"]]),
    [["Off", "false"], ["Ghost", "true"], ["Active", "false"]]);
});

test("changing the mode needs a confirm step and sends expected_version, CSRF and a request ID", async () => {
  const view = harness({ replies: { [CONTROLS]: [{ body: { name: "schedule_mode", value: "active", version: 4 } }] },
    reload: [state({ schedule_mode: "active", schedule_version: 4 })] });
  await flush();
  modeButton(view, "Active").click();
  await flush();
  assert.equal(view.posts().length, 0, "selecting a mode alone must not POST");
  assert.equal(view.get("#rc-confirm").hidden, false);
  assert.equal(view.get("#rc-confirm-title").textContent, "Switch to Active?");
  assert.equal(modeButton(view, "Ghost").attributes["aria-pressed"], "true", "saved mode stays shown until confirmed");
  view.get("#rc-confirm-yes").click();
  await flush();
  const [post] = view.posts();
  assert.equal(post.options.headers["X-CSRF-Token"], token);
  assert.equal(post.options.headers["X-Scan-Request"], "1");
  assert.match(post.body.request_id, /^[0-9a-f]{32}$/);
  assert.deepEqual({ ...post.body, request_id: undefined }, { control: "schedule_mode", value: "active", expected_version: 3, request_id: undefined });
  assert.equal(view.get("#rc-confirm").hidden, true);
  assert.equal(modeButton(view, "Active").attributes["aria-pressed"], "true");
  assert.match(view.get("#rc-status").textContent, /Saved: Active mode/);
});

test("cancel sends nothing; picking the saved mode does nothing", async () => {
  const view = harness();
  await flush();
  modeButton(view, "Ghost").click();
  assert.equal(view.get("#rc-confirm").hidden, true);
  modeButton(view, "Off").click();
  assert.equal(view.get("#rc-confirm").hidden, false);
  view.get("#rc-confirm-no").click();
  assert.equal(view.get("#rc-confirm").hidden, true);
  assert.equal(view.posts().length, 0);
});

test("a retry after a network failure reuses the request ID; a new action gets a fresh one", async () => {
  const view = harness({ replies: { [CONTROLS]: [
    "network", { body: { name: "schedule_mode", value: "off", version: 4 } }, { body: { name: "schedule_mode", value: "active", version: 5 } },
  ] }, reload: [state({ schedule_mode: "off", schedule_version: 4 })] });
  await flush();
  modeButton(view, "Off").click();
  view.get("#rc-confirm-yes").click();
  await flush();
  assert.match(view.get("#rc-status").textContent, /Can't reach the server\. Confirm again to retry/);
  assert.equal(view.get("#rc-confirm").hidden, false, "the confirm panel stays open for the retry");
  view.get("#rc-confirm-yes").click();
  await flush();
  const [first, second] = view.posts();
  assert.equal(second.body.request_id, first.body.request_id);
  assert.deepEqual(second.body, first.body);
  modeButton(view, "Active").click();
  view.get("#rc-confirm-yes").click();
  await flush();
  const third = view.posts()[2];
  assert.notEqual(third.body.request_id, first.body.request_id);
  assert.equal(third.body.expected_version, 4);
});

test("409 reloads the state, closes the panel and asks again", async () => {
  const view = harness({ replies: { [CONTROLS]: [{ status: 409, body: { error: "changed" } }] },
    reload: [state({ schedule_mode: "off", schedule_version: 4 })] });
  await flush();
  modeButton(view, "Active").click();
  view.get("#rc-confirm-yes").click();
  await flush();
  assert.equal(view.calls.filter(call => call.options.method === "GET").length, 2);
  assert.equal(view.get("#rc-confirm").hidden, true);
  assert.match(view.get("#rc-status").textContent, /Something changed\. Reloaded/);
  assert.equal(modeButton(view, "Off").attributes["aria-pressed"], "true");
  modeButton(view, "Active").click();
  view.get("#rc-confirm-yes").click();
});

test("pause and resume have their own confirm panel and use the pause version", async () => {
  const view = harness({ initial: state({ paused: true, pause_source: "legacy_switch", pause_version: 0 }),
    replies: { [CONTROLS]: [{ body: { name: "pause", value: "running", version: 1 } }] },
    reload: [state({ pause_version: 1 })] });
  await flush();
  assert.equal(view.get("#rc-pause").textContent, "Resume");
  assert.match(view.get("#rc-pause-note").textContent, /repricer stop switch/);
  view.get("#rc-pause").click();
  assert.equal(view.posts().length, 0);
  assert.match(view.get("#rc-confirm-title").textContent, /Resume/);
  view.get("#rc-confirm-yes").click();
  await flush();
  assert.deepEqual({ ...view.posts()[0].body, request_id: undefined }, { control: "pause", value: "running", expected_version: 0, request_id: undefined });
  assert.equal(view.get("#rc-pause").textContent, "Pause");
});

test("pause panel states what pausing blocks", async () => {
  const view = harness();
  await flush();
  view.get("#rc-pause").click();
  assert.equal(view.get("#rc-confirm-text").textContent, "Stops all price changes.");
});

test("scheduler not running and blocked Active are shown from actual state", async () => {
  const view = harness({ initial: state({ paused: true, active_blocked: "Active repricing is paused.",
    scheduler: { running: false, owner: "none", detail: "No InventoryIQ job owner runs in this server process." } }) });
  await flush();
  assert.equal(view.get("#rc-scheduler").textContent, "Scheduler off.");
  assert.equal(view.get("#rc-blocked").hidden, false);
  assert.equal(view.get("#rc-blocked").textContent, "Blocked: Active repricing is paused.");
  assert.match(view.get("#rc-pause-note").textContent, /Paused/);
  const clear = harness();
  await flush();
  assert.equal(clear.get("#rc-blocked").hidden, true);
});

test("Run active now reviews first; confirm is a separate button and shows the counts", async () => {
  const review = { review_run_id: "b".repeat(32), decreases: [decrease(), decrease({ listing_id: "L-8", inventory_id: "INV-000008", size: null })],
    review_token: "signed-token", expires_in_seconds: 600, active_blocked: null };
  const counts = { confirmed: 1, held: 1, failed: 0, unresolved: 0, unattempted: 0 };
  const view = harness({ replies: { [REVIEW]: [{ body: review }], [CONFIRM]: [{ body: { run_id: "c".repeat(32), status: "completed", note: null, counts } }] } });
  await flush();
  view.get("#rc-review").click();
  await flush();
  assert.equal(view.posts().length, 1);
  assert.deepEqual(Object.keys(view.posts()[0].body), ["request_id"]);
  assert.equal(view.get("#rc-review-panel").hidden, false);
  const rows = view.get("#rc-decreases").children;
  assert.equal(rows.length, 2);
  const link = rows[0].walk().find(node => node.href);
  assert.equal(link.href, "/stock/INV-000009");
  assert.ok(rows[0].all("CAD $150.00").length && rows[0].all("CAD $140.00").length && rows[0].all("Lowest allowed $120.00").length);
  assert.ok(rows[1].all("Unknown product").length === 0 && rows[1].all("ModelA Low · ZZ0019-904 · size unknown").length);
  assert.equal(view.get("#rc-active-confirm").hidden, false);
  assert.equal(view.get("#rc-active-confirm").textContent, "Send 2 changes to StockX");
  view.get("#rc-active-confirm").click();
  await flush();
  assert.deepEqual(view.posts()[1].body.review_token, "signed-token");
  assert.equal(view.get("#rc-result").hidden, false);
  assert.match(view.get("#rc-result").textContent, /1 verified · 1 held · 0 failed · 0 unresolved · 0 not attempted/);
  assert.equal(view.get("#rc-review-panel").hidden, true);
});

test("a review with no decreases says so and offers no confirm button", async () => {
  const view = harness({ replies: { [REVIEW]: [{ body: { review_run_id: "b".repeat(32), decreases: [], review_token: null, expires_in_seconds: null, active_blocked: null } }] } });
  await flush();
  view.get("#rc-review").click();
  await flush();
  assert.match(view.get("#rc-review-summary").textContent, /Nothing to lower right now/);
  assert.equal(view.get("#rc-active-confirm").hidden, true);
});

test("a blocked review shows the reason and no confirm button", async () => {
  const review = { review_run_id: "b".repeat(32), decreases: [decrease()], review_token: "tok", expires_in_seconds: 600, active_blocked: "A price change needs review before more Active writes." };
  const view = harness({ replies: { [REVIEW]: [{ body: review }] } });
  await flush();
  view.get("#rc-review").click();
  await flush();
  assert.match(view.get("#rc-blocked").textContent, /needs review before more Active writes/);
  assert.equal(view.get("#rc-active-confirm").hidden, true);
});

test("a preview that verifies the earlier update clears the previous block", async () => {
  const initial = state({ unresolved_attempts: 1, attempts: [attempt()],
    active_blocked: "A price change needs review before more Active writes." });
  const review = { review_run_id: "b".repeat(32), decreases: [decrease()], review_token: "tok",
    expires_in_seconds: 600, active_blocked: null };
  const view = harness({ initial, replies: { [REVIEW]: [{ body: review }] }, reload: [state()] });
  await flush();
  assert.equal(view.get("#rc-blocked").hidden, false);
  view.get("#rc-review").click();
  await flush();
  assert.equal(view.get("#rc-blocked").hidden, true);
  assert.equal(view.get("#rc-active-confirm").hidden, false);
  assert.deepEqual(view.posts().map(post => post.url), [REVIEW]);
});

test("review retry after a network failure reuses the ID; a later review is fresh", async () => {
  const empty = { review_run_id: "b".repeat(32), decreases: [], review_token: null, expires_in_seconds: null, active_blocked: null };
  const view = harness({ replies: { [REVIEW]: ["network", { body: empty }, { body: empty }] } });
  await flush();
  view.get("#rc-review").click(); await flush();
  view.get("#rc-review").click(); await flush();
  view.get("#rc-review").click(); await flush();
  const [a, b, c] = view.posts().map(post => post.body.request_id);
  assert.equal(a, b);
  assert.notEqual(c, a);
});

test("confirm 409 drops the review and asks for a fresh one; nothing is retried", async () => {
  const review = { review_run_id: "b".repeat(32), decreases: [decrease()], review_token: "tok", expires_in_seconds: 600, active_blocked: null };
  const view = harness({ replies: { [REVIEW]: [{ body: review }], [CONFIRM]: [{ status: 409, body: { error: "expired" } }] } });
  await flush();
  view.get("#rc-review").click(); await flush();
  view.get("#rc-active-confirm").click(); await flush();
  assert.equal(view.posts().filter(post => post.url === CONFIRM).length, 1);
  assert.equal(view.get("#rc-review-panel").hidden, true);
  assert.match(view.get("#rc-status").textContent, /Preview expired\. Nothing sent/);
});

test("confirm 503 is uncertain: no automatic retry, review dropped, attempts reloaded", async () => {
  const review = { review_run_id: "b".repeat(32), decreases: [decrease()], review_token: "tok", expires_in_seconds: 600, active_blocked: null };
  const view = harness({ replies: { [REVIEW]: [{ body: review }], [CONFIRM]: [{ status: 503, body: { error: "uncertain" } }] },
    reload: [state({ unresolved_attempts: 1, active_blocked: "A price change needs review before more Active writes.", attempts: [attempt()] })] });
  await flush();
  view.get("#rc-review").click(); await flush();
  view.get("#rc-active-confirm").click(); await flush();
  await flush();
  assert.equal(view.posts().filter(post => post.url === CONFIRM).length, 1, "503 must not be retried");
  assert.match(view.get("#rc-status").textContent, /Result unclear\. Recheck items under Needs review/);
  assert.equal(view.get("#rc-review-panel").hidden, true);
  assert.equal(view.get("#rc-attempts-wrap").hidden, false);
  assert.equal(view.get("#rc-attempts").children.length, 1);
});

test("confirm retry after a network failure keeps the review and reuses the request ID", async () => {
  const review = { review_run_id: "b".repeat(32), decreases: [decrease()], review_token: "tok", expires_in_seconds: 600, active_blocked: null };
  const counts = { confirmed: 1, held: 0, failed: 0, unresolved: 0, unattempted: 0 };
  const view = harness({ replies: { [REVIEW]: [{ body: review }], [CONFIRM]: ["network", { body: { run_id: "c".repeat(32), status: "completed", note: null, counts } }] } });
  await flush();
  view.get("#rc-review").click(); await flush();
  view.get("#rc-active-confirm").click(); await flush();
  assert.equal(view.get("#rc-review-panel").hidden, false);
  assert.equal(view.get("#rc-active-confirm").hidden, false);
  view.get("#rc-active-confirm").click(); await flush();
  const confirms = view.posts().filter(post => post.url === CONFIRM);
  assert.equal(confirms.length, 2);
  assert.equal(confirms[0].body.request_id, confirms[1].body.request_id);
  assert.match(view.get("#rc-result").textContent, /1 verified/);
});

test("buttons are disabled while a request is in flight and a second click is ignored", async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const nodes = new Map(), get = key => { if (!nodes.has(key)) nodes.set(key, new Element()); return nodes.get(key); };
  const calls = [];
  const send = async (url, options = {}) => {
    calls.push(url);
    if (options.method === "GET") return json(state());
    await gate;
    return json({ review_run_id: "b".repeat(32), decreases: [], review_token: null, expires_in_seconds: null, active_blocked: null });
  };
  bootRepricerControls({ document: { querySelector: get, createElement: () => new Element() }, fetch: send,
    crypto: { getRandomValues: bytes => bytes.fill(1) } });
  await flush();
  get("#rc-review").click();
  get("#rc-review").click();
  await flush();
  assert.equal(get("#rc-review").disabled, true);
  assert.equal(get("#rc-pause").disabled, true);
  assert.ok(get("#rc-mode").children.every(node => node.disabled));
  assert.equal(calls.filter(url => url === REVIEW).length, 1);
  release(); await flush();
  assert.equal(get("#rc-review").disabled, false);
});

test("recheck offers a decision only for an ambiguous finding and accepts that exact observation", async () => {
  const view = harness({ initial: state({ unresolved_attempts: 1, attempts: [attempt()] }),
    replies: { [RECHECK]: [
      { body: { observed: "old_ask_unchanged", live_status: "uncertain" } },
      { body: { observed: "old_ask_unchanged", live_status: "failed" } },
    ] },
    reload: [state({ unresolved_attempts: 1, attempts: [attempt()] }), state()] });
  await flush();
  assert.equal(view.get("#rc-attempts-wrap").hidden, false);
  const item = () => view.get("#rc-attempts").children[0];
  assert.ok(item().all("INV-000001").length);
  assert.equal(item().walk().find(node => node.href)?.href, "/stock/INV-000001");
  assert.equal(item().all("Mark as").length, 0);
  item().walk().find(node => node.textContent === "Check StockX").click();
  await flush();
  assert.deepEqual(view.posts()[0].body, { run_id: runId, listing_id: "L-1", accept: false });
  assert.equal(view.get("#rc-status").textContent, "");
  assert.ok(item().all("outcome of this update is unverified").length);
  const accept = item().walk().find(node => node.textContent === "Mark as not applied");
  assert.ok(accept);
  accept.click();
  await flush();
  assert.deepEqual(view.posts()[1].body, { run_id: runId, listing_id: "L-1", accept: "old_ask_unchanged" });
  assert.equal(view.get("#rc-attempts-wrap").hidden, true);
  assert.match(view.get("#rc-status").textContent, /Recorded as not applied/);
});

test("new_ask_seen offers Mark as applied; a verified recheck resolves without approval", async () => {
  const view = harness({ initial: state({ unresolved_attempts: 2, attempts: [attempt(), attempt({ listing_id: "L-2", inventory_id: "INV-000002" })] }),
    replies: { [RECHECK]: [{ body: { observed: "new_ask_seen", live_status: "uncertain" } }, { body: { observed: "new_ask_verified", live_status: "confirmed" } }] },
    reload: [state({ unresolved_attempts: 2, attempts: [attempt(), attempt({ listing_id: "L-2", inventory_id: "INV-000002" })] }),
      state({ unresolved_attempts: 1, attempts: [attempt()] })] });
  await flush();
  const list = () => view.get("#rc-attempts").children;
  list()[0].walk().find(node => node.textContent === "Check StockX").click();
  await flush();
  assert.ok(list()[0].walk().some(node => node.textContent === "Mark as applied"));
  list()[1].walk().find(node => node.textContent === "Check StockX").click();
  await flush();
  assert.equal(view.get("#rc-attempts").children.length, 1);
  assert.equal(view.get("#rc-status").textContent, "INV-000002: Price change verified on StockX.");
});

test("a failed recheck reports that nothing changed and keeps the attempt", async () => {
  const view = harness({ initial: state({ attempts: [attempt()] }), replies: { [RECHECK]: [{ status: 503, body: { error: "StockX could not be read. Nothing was changed." } }] } });
  await flush();
  view.get("#rc-attempts").children[0].walk().find(node => node.textContent === "Check StockX").click();
  await flush();
  assert.match(view.get("#rc-status").textContent, /Nothing was changed/);
  assert.equal(view.get("#rc-attempts").children.length, 1);
});

test("a changed finding stays open and needs a new decision", async () => {
  const view = harness({ initial: state({ attempts: [attempt()] }), replies: { [RECHECK]: [
    { body: { observed: "new_ask_seen", live_status: "uncertain" } },
    { body: { observed: "old_ask_unchanged", live_status: "uncertain" } },
  ] } });
  const button = label => view.get("#rc-attempts").walk().find(node => node.textContent === label);
  await flush();
  button("Check StockX").click(); await flush();
  button("Mark as applied").click(); await flush();
  assert.equal(view.posts()[1].body.accept, "new_ask_seen");
  assert.match(view.get("#rc-status").textContent, /finding changed/);
  assert.ok(button("Mark as not applied"));
  button("Keep open").click();
  assert.equal(view.posts().length, 2);
  assert.ok(button("Check StockX"));
});
