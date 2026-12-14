// Owner repricer controls for Operations: schedule mode, pause, reviewed manual Active, attempt rechecks.
// Money arrives as exact strings and is only displayed, never computed. All data is rendered with textContent.

export const MODES = ["off", "ghost", "active"];
const MODE_LABEL = { off: "Off", ghost: "Ghost", active: "Active" };
const MODE_MEANING = {
  off: "No scheduled runs.",
  ghost: "Reports what it would change; sends nothing.",
  active: "Lowers prices at 9:00 and 21:00.",
};
const COUNT_KEYS = ["confirmed", "held", "failed", "unresolved", "unattempted"];
const UNIT = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const REQUEST_ID = /^[0-9a-f]{32}$/;
const AMOUNT = /^-?\d{1,10}\.\d{2}$/;
const UNRESOLVED = ["prepared", "submitted", "uncertain"];

export const modeLabel = mode => MODE_LABEL[mode] || "Unknown";

export function newRequestId(crypto) {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}
export const isRequestId = value => typeof value === "string" && REQUEST_ID.test(value);

// One ID per user action. It is kept while the outcome is unknown (network failure) and dropped once the
// server answered definitively, so a retry of the same action reuses it and a new action gets a fresh one.
export function createRequestIds(crypto) {
  const ids = new Map();
  return {
    get(key) { if (!ids.has(key)) ids.set(key, newRequestId(crypto)); return ids.get(key); },
    clear(key) { ids.delete(key); },
    has: key => ids.has(key),
  };
}

const money = value => value === null || typeof value === "string" && AMOUNT.test(value);
const text = value => value === null || typeof value === "string";
export function validateState(body) {
  const bad = () => { throw new Error("Unexpected reply. Reload."); };
  if (!body || typeof body !== "object") bad();
  if (body.enabled === false) return { enabled: false };
  if (body.enabled !== true || typeof body.csrf_token !== "string" || !MODES.includes(body.schedule_mode) ||
      !Number.isSafeInteger(body.schedule_version) || !Number.isSafeInteger(body.pause_version) ||
      typeof body.paused !== "boolean" || !["app", "legacy_switch"].includes(body.pause_source) ||
      !Number.isSafeInteger(body.unresolved_attempts) || !text(body.active_blocked) ||
      !body.scheduler || typeof body.scheduler.running !== "boolean" || !Array.isArray(body.attempts)) bad();
  for (const row of body.attempts) {
    if (!row || !isRequestId(row.run_id) || typeof row.listing_id !== "string" || !text(row.inventory_id) ||
        !money(row.current_ask) || !money(row.proposed) || typeof row.live_status !== "string") bad();
  }
  return body;
}

export function formatToronto(value) {
  if (typeof value !== "string" || Number.isNaN(Date.parse(value))) return null;
  return new Date(value).toLocaleString("en-CA", { timeZone: "America/Toronto", dateStyle: "medium", timeStyle: "short" }) + " Toronto";
}

export function schedulerLine(scheduler) {
  const next = formatToronto(scheduler.next_repricer_at);
  if (scheduler.running) return `Scheduler on${next ? ` · next ${next}` : ""}`;
  return "Scheduler off.";
}

export function savedModeLine(state) {
  const source = state.schedule_mode_source === "default" ? " (default)" : "";
  return `${modeLabel(state.schedule_mode)}${source}: ${MODE_MEANING[state.schedule_mode]}`;
}

export function pauseLine(state) {
  const source = state.pause_source === "legacy_switch" ? " (set by the repricer stop switch)" : "";
  return state.paused
    ? `Paused — no price changes.${source}`
    : `Not paused.${source}`;
}

export function modeChangePanel(from, to) {
  return {
    title: `Switch to ${modeLabel(to)}?`,
    body: MODE_MEANING[to],
    confirm: `Confirm ${modeLabel(to)}`,
  };
}
export function pauseChangePanel(paused) {
  return paused
    ? { title: "Resume?", body: "Active mode can change prices again.", confirm: "Resume" }
    : { title: "Pause?", body: "Stops all price changes.", confirm: "Pause" };
}

export function decreaseRow(row) {
  const size = row.size ? `size ${row.size}` : "size unknown";
  return {
    id: row.inventory_id, href: UNIT.test(row.inventory_id || "") ? `/stock/${row.inventory_id}` : null,
    product: [row.product_name || "Unknown product", row.style_code, size].filter(Boolean).join(" · "),
    floor: `Lowest allowed ${row.min_ask === null || row.min_ask === undefined ? "?" : `$${row.min_ask}`}`,
  };
}

export function countsSummary(counts) {
  const c = counts || {};
  const n = key => Number.isSafeInteger(c[key]) ? c[key] : 0;
  return `${n("confirmed")} verified · ${n("held")} held · ${n("failed")} failed · ${n("unresolved")} unresolved · ${n("unattempted")} not attempted`;
}

export function recheckExplanation(observed) {
  switch (observed) {
    case "new_ask_verified": return { text: "Price change verified on StockX.", accept: null };
    case "operation_failed": return { text: "Failed on StockX.", accept: null };
    case "old_ask_unchanged": return {
      text: "StockX still shows the previous ask. The outcome of this update is unverified.",
      accept: { label: "Mark as not applied", observed },
    };
    case "new_ask_seen": return {
      text: "StockX shows the proposed ask. Recording this unverified update as applied counts toward the daily price-drop limit.",
      accept: { label: "Mark as applied", observed },
    };
    default: return { text: "StockX hasn’t confirmed the outcome. Check again later.", accept: null };
  }
}

// Classify one HTTP outcome. 409 means stale/changed; 503 means uncertain; a thrown fetch means no answer.
export async function postControl({ send, token, path, payload }) {
  let response;
  try {
    response = await send(path, {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": token },
      body: JSON.stringify(payload),
    });
  } catch { return { kind: "network" }; }
  const body = await readBody(response);
  if (response.status === 401) return { kind: "auth", body };
  if (response.ok) return { kind: "ok", body };
  if (response.status === 409) return { kind: "stale", body };
  if (response.status === 503) return { kind: "uncertain", body };
  return { kind: "error", status: response.status, body };
}

async function readBody(response) {
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) return null;
  try { return JSON.parse(await response.text()); } catch { return null; }
}
const serverMessage = (outcome, fallback) =>
  typeof outcome.body?.error === "string" ? outcome.body.error.slice(0, 200) : fallback;

export function bootRepricerControls({ document, fetch: send, crypto, search = "" }) {
  const $ = selector => document.querySelector(selector);
  const root = $("#repricer-app-controls");
  const el = {
    status: $("#rc-status"), body: $("#rc-body"), scheduler: $("#rc-scheduler"), mode: $("#rc-mode"), modeNote: $("#rc-mode-note"),
    pause: $("#rc-pause"), pauseNote: $("#rc-pause-note"), confirm: $("#rc-confirm"), confirmTitle: $("#rc-confirm-title"),
    confirmText: $("#rc-confirm-text"), confirmYes: $("#rc-confirm-yes"), confirmNo: $("#rc-confirm-no"),
    blocked: $("#rc-blocked"), review: $("#rc-review"), reviewPanel: $("#rc-review-panel"), reviewSummary: $("#rc-review-summary"),
    decreases: $("#rc-decreases"), activeConfirm: $("#rc-active-confirm"), reviewClose: $("#rc-review-close"), result: $("#rc-result"),
    attemptsWrap: $("#rc-attempts-wrap"), attempts: $("#rc-attempts"),
  };
  const ids = createRequestIds(crypto);
  const checkRun = new URLSearchParams(search).get("check_run");
  let data = null, token = null, busy = false, pending = null, review = null, result = null, message = "", failed = false;
  const observed = new Map();
  let generation = 0, focusAttempt = null;

  const say = (words, error = false) => { message = words; failed = error; };
  const create = (tag, words, className) => {
    const node = document.createElement(tag);
    if (words !== undefined) node.textContent = words;
    if (className) node.className = className;
    return node;
  };
  const price = value => value == null ? "Unavailable" : `CAD $${value}`;
  function comparison(entries) {
    const dl = create("dl", undefined, "price-comparison");
    for (const [label, value] of entries) {
      const cell = create("div");
      cell.append(create("dt", label), create("dd", price(value)));
      dl.append(cell);
    }
    return dl;
  }

  function render() {
    root.hidden = !data && !message;
    el.status.textContent = message; el.status.className = failed ? "status error" : "status";
    el.body.hidden = !data;
    el.attemptsWrap.hidden = !data?.attempts.length;
    if (!data) return;
    el.scheduler.textContent = schedulerLine(data.scheduler);
    el.mode.replaceChildren(...MODES.map(mode => {
      const button = create("button", modeLabel(mode), "secondary");
      button.type = "button"; button.disabled = busy;
      button.setAttribute("aria-pressed", String(mode === data.schedule_mode));
      button.addEventListener("click", () => selectMode(mode));
      return button;
    }));
    el.modeNote.textContent = savedModeLine(data);
    el.pause.textContent = data.paused ? "Resume" : "Pause";
    el.pause.disabled = busy;
    el.pauseNote.textContent = pauseLine(data);
    el.confirm.hidden = !pending;
    if (pending) {
      el.confirmTitle.textContent = pending.panel.title; el.confirmText.textContent = pending.panel.body;
      el.confirmYes.textContent = pending.panel.confirm; el.confirmYes.disabled = busy; el.confirmNo.disabled = busy;
    }
    el.blocked.hidden = !data.active_blocked;
    el.blocked.textContent = data.active_blocked ? `Blocked: ${data.active_blocked}` : "";
    el.review.disabled = busy || Boolean(review && ids.has(`confirm:${review.review_run_id}`));
    el.reviewPanel.hidden = !review;
    if (review) {
      const list = review.decreases;
      el.reviewSummary.textContent = review.preview_issue || (list.length
        ? `Review ${list.length} proposed price ${list.length === 1 ? "change" : "changes"}`
        : "Nothing to lower right now.");
      el.decreases.replaceChildren(...list.map(row => {
        const view = decreaseRow(row), item = create("li");
        const box = create("div");
        const id = view.href ? create("a", view.product) : create("strong", view.product);
        if (view.href) id.href = view.href;
        box.append(id, create("small", view.id || ""), comparison([["Current ask", row.current_ask], ["Proposed ask", row.proposed]]),
          create("small", view.floor));
        item.append(box);
        return item;
      }));
      el.activeConfirm.hidden = !list.length || typeof review.review_token !== "string" || !review.review_token ||
        Boolean(data.active_blocked);
      el.activeConfirm.textContent = `Send ${list.length} change${list.length === 1 ? "" : "s"} to StockX`;
      el.activeConfirm.disabled = busy;
      el.reviewClose.disabled = busy || ids.has(`confirm:${review.review_run_id}`);
    }
    el.result.hidden = !result;
    el.result.textContent = result ? `${countsSummary(result.counts)}.${result.status !== "completed" && result.note ? ` ${result.note}` : ""}` : "";
    let focusTarget;
    el.attempts.replaceChildren(...data.attempts.map(attempt => {
      const key = `${attempt.run_id}:${attempt.listing_id}`, seen = observed.get(key);
      const item = create("li"), box = create("div");
      item.setAttribute("data-run", attempt.run_id);
      const label = [attempt.product_name || "Unknown product", attempt.size ? `Size ${attempt.size}` : "", attempt.style_code].filter(Boolean).join(" · ");
      const linked = UNIT.test(attempt.inventory_id || "");
      const id = linked ? create("a", label) : create("strong", label);
      if (linked) id.href = `/stock/${attempt.inventory_id}`;
      box.append(id, create("small", [attempt.inventory_id, `Listing ${attempt.listing_id}`].filter(Boolean).join(" · ")),
        comparison([["Previous ask", attempt.current_ask], ["Proposed ask", attempt.proposed]]));
      const recheck = create("button", "Check StockX", "secondary");
      recheck.type = "button"; recheck.disabled = busy;
      recheck.addEventListener("click", () => recheckAttempt(attempt, false));
      if (seen?.accept) {
        const decision = create("section", undefined, "price-decision");
        const heading = create("h4", "Review StockX finding");
        heading.tabIndex = -1;
        const amount = seen.accept.observed === "new_ask_seen" ? attempt.proposed : attempt.current_ask;
        decision.append(heading, create("p", price(amount), "price-observed"), create("p", seen.text));
        const actions = create("div", undefined, "rc-actions"), keep = create("button", "Keep open", "secondary");
        keep.type = "button"; keep.disabled = busy;
        keep.addEventListener("click", () => { observed.delete(key); focusAttempt = key; render(); });
        const accept = create("button", seen.accept.label, "primary");
        accept.type = "button"; accept.disabled = busy;
        accept.addEventListener("click", () => recheckAttempt(attempt, seen.accept.observed));
        actions.append(keep, accept); decision.append(actions); box.append(decision);
        if (focusAttempt === key) focusTarget = heading;
      } else {
        if (seen) box.append(create("p", seen.text));
        box.append(recheck);
        if (focusAttempt === key) focusTarget = recheck;
      }
      item.append(box);
      return item;
    }));
    if (focusAttempt && !busy) {
      const target = focusTarget || el.status;
      if (target === el.status) target.tabIndex = -1;
      target.focus?.();
      focusAttempt = null;
    }
  }

  async function load() {
    const current = ++generation;
    let response;
    try {
      response = await send("/api/operations/repricer/controls", {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      });
    } catch { if (current === generation) { say("Can't reach the server. Reload.", true); render(); } return false; }
    if (current !== generation) return false;
    try {
      if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
      const body = await readBody(response);
      if (!response.ok) throw new Error("Unavailable. Reload.");
      const next = validateState(body);
      if (!next.enabled) { data = null; say(""); render(); return false; }
      data = next; token = next.csrf_token;
      for (const key of [...observed.keys()]) if (!data.attempts.some(a => `${a.run_id}:${a.listing_id}` === key)) observed.delete(key);
      render();
      return true;
    } catch (error) { say(error.message, true); render(); return false; }
  }

  async function guarded(task) {
    if (busy) return;
    busy = true; render();
    try { await task(); } finally { busy = false; render(); }
  }

  function selectMode(mode) {
    if (busy || !data || mode === data.schedule_mode) return;
    pending = { control: "schedule_mode", value: mode, expected_version: data.schedule_version, panel: modeChangePanel(data.schedule_mode, mode) };
    say(""); render();
  }
  function selectPause() {
    if (busy || !data) return;
    pending = { control: "pause", value: data.paused ? "running" : "paused", expected_version: data.pause_version, panel: pauseChangePanel(data.paused) };
    say(""); render();
  }
  function cancel() { if (busy) return; pending = null; say(""); render(); }

  const authLost = () => { say("Signed out. Reload and sign in.", true); };

  function confirmChange() {
    if (!pending) return Promise.resolve();
    const change = pending, key = `change:${change.control}:${change.value}:${change.expected_version}`;
    return guarded(async () => {
      const outcome = await postControl({ send, token, path: "/api/operations/repricer/controls",
        payload: { request_id: ids.get(key), control: change.control, value: change.value, expected_version: change.expected_version } });
      if (outcome.kind === "network") { say("Can't reach the server. Confirm again to retry.", true); return; }
      if (outcome.kind === "uncertain") { say(serverMessage(outcome, "Not confirmed. Reload and check before retrying."), true); return; }
      ids.clear(key); pending = null;
      if (outcome.kind === "auth") { authLost(); return; }
      if (outcome.kind === "stale") {
        say("Something changed. Reloaded — check and try again.", true);
        await load(); return;
      }
      if (outcome.kind === "error") { say(serverMessage(outcome, "Not accepted. Reload and retry."), true); return; }
      say(`Saved: ${change.control === "pause" ? (change.value === "paused" ? "paused" : "running") : `${modeLabel(change.value)} mode`}.`);
      await load();
    });
  }

  function reviewActive() {
    if (busy || !data) return Promise.resolve();
    if (review && ids.has(`confirm:${review.review_run_id}`)) return Promise.resolve();
    return guarded(async () => {
      review = null; result = null;
      say("Checking prices…"); render();
      const outcome = await postControl({ send, token, path: "/api/operations/repricer/active/review", payload: { request_id: ids.get("review") } });
      if (outcome.kind === "network") { say("Can't reach the server. Nothing changed.", true); return; }
      ids.clear("review");
      if (outcome.kind === "auth") { authLost(); return; }
      if (outcome.kind !== "ok" || !isRequestId(outcome.body?.review_run_id) || !Array.isArray(outcome.body.decreases) ||
          !outcome.body.decreases.every(row => row && UNIT.test(row.inventory_id || "") &&
            typeof row.listing_id === "string" && typeof row.current_ask === "string" && money(row.current_ask) &&
            typeof row.proposed === "string" && money(row.proposed) && money(row.min_ask))) {
        say(serverMessage(outcome, "Preview failed. Nothing changed."), true); return;
      }
      review = outcome.body;
      const cleared = data.active_blocked && outcome.body.active_blocked === null;
      if (text(outcome.body.active_blocked)) data.active_blocked = outcome.body.active_blocked;
      if (cleared) await load();
      say("");
    });
  }

  function confirmActive() {
    if (!review || !review.decreases.length || typeof review.review_token !== "string" ||
        !review.review_token || data.active_blocked) return Promise.resolve();
    const key = `confirm:${review.review_run_id}`;
    return guarded(async () => {
      const outcome = await postControl({ send, token, path: "/api/operations/repricer/active/confirm",
        payload: { request_id: ids.get(key), review_token: review.review_token } });
      if (outcome.kind === "network" || (outcome.kind === "ok" &&
          !COUNT_KEYS.every(name => Number.isSafeInteger(outcome.body?.counts?.[name]) && outcome.body.counts[name] >= 0))) {
        say("Result unclear. Check Needs review or retry this same confirmation.", true);
        await load(); return;
      }
      ids.clear(key); review = null;
      if (outcome.kind === "auth") { authLost(); return; }
      if (outcome.kind === "stale") { say("Preview expired. Nothing sent. Preview again.", true); await load(); return; }
      if (outcome.kind === "uncertain") {
        say("Result unclear. Recheck items under Needs review before running again.", true);
        await load(); return;
      }
      if (outcome.kind === "error" || !outcome.body?.counts) { say(serverMessage(outcome, "Not accepted. Nothing changed."), true); return; }
      result = outcome.body; say("");
      await load();
    });
  }

  function recheckAttempt(attempt, accept) {
    const key = `${attempt.run_id}:${attempt.listing_id}`;
    if (accept && observed.get(key)?.accept?.observed !== accept) return Promise.resolve();
    return guarded(async () => {
      say("Checking StockX…"); render();
      const outcome = await postControl({ send, token, path: "/api/operations/repricer/attempts/recheck",
        payload: { run_id: attempt.run_id, listing_id: attempt.listing_id, accept } });
      if (outcome.kind === "network") { say("Can't reach the server. Try again.", true); return; }
      if (outcome.kind === "auth") { authLost(); return; }
      if (outcome.kind !== "ok" || typeof outcome.body?.observed !== "string" ||
          ![...UNRESOLVED, "confirmed", "failed"].includes(outcome.body.live_status)) {
        say(serverMessage(outcome, "Couldn't read StockX."), true);
        if (outcome.kind === "stale") await load();
        return;
      }
      const view = recheckExplanation(outcome.body.observed);
      focusAttempt = key;
      if (!UNRESOLVED.includes(outcome.body.live_status)) {
        observed.delete(key);
        const recorded = { old_ask_unchanged: "Recorded as not applied.", new_ask_seen: "Recorded as applied." };
        say(`${attempt.product_name || attempt.inventory_id || attempt.listing_id}: ${recorded[outcome.body.observed] || view.text}`);
      } else {
        observed.set(key, view);
        say(accept && accept !== outcome.body.observed ? "The StockX finding changed. Check the new result." : "");
      }
      await load();
    });
  }

  el.pause.addEventListener("click", selectPause);
  el.confirmYes.addEventListener("click", () => { void confirmChange(); });
  el.confirmNo.addEventListener("click", cancel);
  el.review.addEventListener("click", async () => {
    await reviewActive();
    if (review) el.reviewSummary.focus?.();
  });
  el.reviewClose.addEventListener("click", () => {
    if (busy || !review || ids.has(`confirm:${review.review_run_id}`)) return;
    review = null; say(""); render(); el.review.focus?.();
  });
  el.activeConfirm.addEventListener("click", () => { void confirmActive(); });
  document.addEventListener?.("repricer-open-checks", async () => {
    if (!busy && await load()) el.attemptsWrap.scrollIntoView({ block: "start" });
  });
  void load().then(loaded => {
    if (!loaded || !isRequestId(checkRun)) return;
    const attempt = el.attempts.querySelector(`[data-run="${checkRun}"]`);
    if (attempt) attempt.scrollIntoView({ block: "start" });
    else {
      say("No price check from this run is in the current queue.");
      render();
      root.scrollIntoView({ block: "start" });
    }
  });
  return { load, selectMode, selectPause, cancel, confirmChange, reviewActive, confirmActive, recheckAttempt,
           snapshot: () => ({ data, pending, review, result, busy, message }) };
}

if (typeof document !== "undefined" && document.querySelector("#repricer-app-controls")) {
  bootRepricerControls({ document, fetch: (...args) => fetch(...args), crypto, search: location.search });
}
