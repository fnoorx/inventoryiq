const id = value => typeof value === "string" && /^[0-9a-f]{32}$/.test(value);
const count = value => Number.isSafeInteger(value) && value >= 0;
const nullableText = value => value === null || typeof value === "string";
const money = value => value === null || typeof value === "string" && /^-?\d{1,10}\.\d{2}$/.test(value);
const moneyFields = ["current_ask", "beat_us", "lowest_ask", "highest_bid", "my_lowest_ask", "floor", "total_cost", "min_ask", "target", "proposed", "stockx_payout", "formula_payout", "proposed_payout"];
const liveCounts = ["suggested_decreases", "confirmed", "held", "failed", "prepared", "submitted", "uncertain", "not_attempted", "unknown"];
const invalid = () => { throw new Error("Couldn't load. Refresh."); };
const runValid = run => run && (id(run.run_id) || run.run_id === null) && nullableText(run.started_at) && nullableText(run.finished_at) &&
  ["completed", "failed", "skipped", "preview", "unknown"].includes(run.status) && ["shadow", "live", "unknown"].includes(run.mode) &&
  (run.requests_made === null || count(run.requests_made));

export async function readRepricerResponse(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!response.ok || !(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Unavailable. Refresh.");
  }
  try { return JSON.parse(await response.text()); }
  catch { throw new Error("Couldn't load. Refresh."); }
}

export function validateReport(body) {
  if (!body || !["isolated_test", "business_readonly"].includes(body.scope) || body.read_only !== true || !runValid(body.run) ||
      !count(body.total_decisions) || !Array.isArray(body.decisions) || body.decisions.length > 100 ||
      !(body.next_after === null || id(body.next_after))) invalid();
  if (body.scope === "business_readonly") {
    const summary = body.live_summary;
    if (body.run.mode === "live") {
      if (!summary || !liveCounts.every(key => count(summary[key])) || typeof summary.needs_review !== "boolean" ||
          summary.suggested_decreases !== liveCounts.slice(1).reduce((total, key) => total + summary[key], 0)) invalid();
    } else if (summary !== null) invalid();
  }
  for (const row of body.decisions) {
    if (!row || !id(row.decision_id) || !nullableText(row.listing_id) || !nullableText(row.inventory_id) ||
        !["hold", "would_lower", "unknown"].includes(row.action) || !nullableText(row.reason) || typeof row.flagged !== "boolean" ||
        !moneyFields.every(key => money(row[key])) ||
        !["inventory_type", "floor_kind", "payout_check", "live_status", "live_operation_id", "live_checked_at"].every(key => nullableText(row[key]))) invalid();
  }
  return body;
}

function formatTime(value) {
  if (!value || Number.isNaN(Date.parse(value))) return "Time unavailable";
  return new Date(value).toLocaleString();
}
function amount(value) { return value === null ? "Unavailable" : `CAD ${value}`; }
function modeLabel(run) { return run.ghost === true ? "Ghost" : run.mode; }

export function bootRepricer({ document, fetch: send, crypto, storage = null, search = "" }) {
  const $ = selector => document.querySelector(selector);
  const status = $("#repricer-status"), actionStatus = $("#repricer-action-status"), reportStatus = $("#repricer-report-status");
  const reportPanel = $("#repricer-report"), reportHeading = $("#repricer-report-heading");
  const controls = $("#repricer-controls"), runs = $("#repricer-runs"), decisions = $("#repricer-decisions"), more = $("#repricer-more");
  let token = null, enabled = false, business = false, busy = false, generation = 0, reportGeneration = 0, chosen = null, cursor = null, pending = null, ghostPending = null;
  const initial = new URLSearchParams(search).get("run");
  try { const saved = storage?.getItem("inventoryiq-test-repricer-request"); if (id(saved)) pending = saved; } catch { /* Storage is optional. */ }
  try { const saved = storage?.getItem("inventoryiq-ghost-repricer-request"); if (id(saved)) ghostPending = saved; } catch { /* Keep identity in memory. */ }
  function buttons() {
    for (const action of ["start", "stop", "run", "ghost"]) $("#repricer-" + action).disabled = busy || !token || !enabled;
    $("#repricer-run").textContent = pending ? "Retry saved test request" : "Run test decisions";
    $("#repricer-ghost").textContent = ghostPending ? "Retry saved Ghost request" : "Run Ghost";
  }
  async function read(url, options = {}) {
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 20_000);
    try { return await readRepricerResponse(await send(url, { method: "GET", credentials: "same-origin", cache: "no-store",
      ...options, signal: controller.signal, headers: { "X-Scan-Request": "1", ...options.headers } })); }
    catch (error) {
      if (error.name === "AbortError") throw new Error("Timed out. Retry is safe.");
      throw error;
    } finally { clearTimeout(timeout); }
  }
  function renderReport(body, append) {
    if (reportPanel) reportPanel.hidden = false;
    if (!append) decisions.replaceChildren();
    chosen = body.run.run_id; cursor = body.next_after; more.hidden = cursor === null;
    const live = body.live_summary;
    const liveText = live ? ` ${live.confirmed} verified changes; ${live.held} held; ${live.failed} failed; ${live.prepared + live.submitted + live.uncertain} unresolved; ${live.not_attempted} not attempted${live.unknown ? `; ${live.unknown} unknown` : ""}. ${live.needs_review ? "Check the run log before retrying." : live.suggested_decreases ? "All changes verified." : "No decreases were suggested."}` : "";
    reportStatus.textContent = `${body.run.status} · ${modeLabel(body.run)} · ${body.total_decisions} saved decisions · ${formatTime(body.run.started_at)}.${liveText}${business ? " Saved ledger only; this page cannot change prices." : " Saved test decisions; no inventory, Sheet or price writes."}`;
    for (const row of body.decisions) {
      const item = document.createElement("li"), heading = document.createElement("strong"), summary = document.createElement("p"), details = document.createElement("details"), title = document.createElement("summary");
      heading.textContent = [row.product_name || "Product unavailable", row.style_code, row.size ? `Size ${row.size}` : null, row.inventory_id || "Unlinked inventory", `Listing ${row.listing_id || "unavailable"}`].filter(Boolean).join(" · ");
      summary.textContent = `${row.action.replaceAll("_", " ")} · ${(row.reason || "No reason recorded").replaceAll("_", " ")}${row.flagged ? " · Needs review" : ""}${body.run.mode === "live" && row.action === "would_lower" ? ` · Live: ${row.live_status || "not attempted"}` : ""}. Current ${amount(row.current_ask)}; proposed ${amount(row.proposed)}.`;
      title.textContent = "All saved inputs and checks"; details.append(title);
      for (const key of moneyFields) {
        const line = document.createElement("p"); line.textContent = `${key.replaceAll("_", " ")}: ${amount(row[key])}`; details.append(line);
      }
      const check = document.createElement("p");
      check.textContent = `Floor: ${row.floor_kind || "?"} · payout check: ${row.payout_check || "?"} · status: ${row.live_status || "none"}${row.live_operation_id ? ` · op ${row.live_operation_id}` : ""}`;
      details.append(check); item.append(heading, summary, details);
      if (/^INV-(?:\d{6}|[1-9]\d{6,})$/.test(row.inventory_id || "") && (row.action === "hold" || row.flagged || ["prepared", "submitted", "uncertain"].includes(row.live_status))) {
        const resolve = document.createElement("a"); resolve.textContent = "Resolve this product";
        resolve.href = `/operations?resolve=${encodeURIComponent(row.inventory_id)}`; item.append(resolve);
      }
      decisions.append(item);
    }
  }
  async function report(runId, after = null) {
    const current = ++reportGeneration; more.disabled = true;
    if (reportPanel) reportPanel.hidden = false;
    if (after === null) reportStatus.textContent = "Loading decisions…";
    try {
      const body = validateReport(await read(`/api/operations/repricer/report/${runId}${after ? `?after=${after}` : ""}`));
      if (current !== reportGeneration) return;
      if (body.scope !== (business ? "business_readonly" : "isolated_test") || body.run.run_id !== runId) invalid();
      renderReport(body, after !== null);
      if (after === null) {
        reportHeading?.focus?.({preventScroll: true});
        reportPanel?.scrollIntoView?.({block: "start"});
      }
    } catch (error) { if (current === reportGeneration) reportStatus.textContent = `${error.message} Previously loaded decisions may be outdated.`; }
    finally { if (current === reportGeneration) more.disabled = false; }
  }
  async function refresh() {
    const current = ++generation;
    try {
      const body = await read("/api/operations/repricer/status");
      if (current !== generation) return;
      if (body?.scope !== (business ? "business_readonly" : "isolated_test") || body.read_only !== true ||
          !(business ? [true, false, null].includes(body.enabled) : typeof body.enabled === "boolean") ||
          typeof body.switch_available !== "boolean" || body.scheduler_running !== (business ? null : false) || !count(body.requests_today) ||
          !count(body.daily_request_cap) || typeof body.requests_utc_day !== "string" || !Array.isArray(body.runs) || body.runs.length > 10 || !body.runs.every(runValid)) invalid();
      status.textContent = business
        ? `Switch: ${!body.switch_available ? "unknown" : body.enabled ? "on" : "off"} · ${body.requests_today}/${body.daily_request_cap} StockX requests today (UTC)`
        : `${body.switch_available ? (body.enabled ? "Test decisions enabled" : "Test decisions stopped") : "Test switch unavailable"}. No scheduler running. ${body.requests_today} / ${body.daily_request_cap} test requests recorded for ${body.requests_utc_day} UTC.`;
      runs.replaceChildren();
      for (const run of body.runs) {
        const item = document.createElement("li"), button = document.createElement("button");
        button.type = "button"; button.className = "secondary"; button.disabled = !id(run.run_id);
        button.textContent = `${run.status} · ${modeLabel(run)} · ${formatTime(run.started_at)}`;
        button.addEventListener("click", () => { void report(run.run_id); }); item.append(button); runs.append(item);
      }
      if (!body.runs.length) { const item = document.createElement("li"); item.textContent = "No saved runs."; runs.append(item); }
    } catch (error) { if (current === generation) status.textContent = `${error.message} Previously loaded status may be outdated.`; }
  }
  async function configure() {
    controls.hidden = true; token = null; enabled = false; buttons();
    try {
      const config = await read("/api/operations/repricer-preview/config");
      if (config?.enabled === false) { status.textContent = "Not available here."; return; }
      if (config?.enabled === true && config.scope === "business_readonly" &&
          config.mode === "saved_reports" && config.controls_enabled === false && !config.csrf_token) {
        business = true;
        document.title = "InventoryIQ · Repricer reports";
        $("#repricer-intro").textContent = "";
        $("#repricer-status-heading").textContent = "Saved status";
        $("#repricer-scope-note").textContent = "Controls are in Operations.";
        $("#repricer-runs-note").textContent = "Last 10 · CAD";
        await refresh();
        if (id(initial)) await report(initial);
        return;
      }
      if (config?.enabled !== true || config.scope !== "isolated_test" || config.mode !== "shadow" || typeof config.controls_enabled !== "boolean" ||
          typeof config.csrf_token !== "string" || !/^[A-Za-z0-9_-]{40,100}$/.test(config.csrf_token)) invalid();
      token = config.csrf_token; enabled = config.controls_enabled; controls.hidden = !enabled; buttons();
      await refresh();
      if (id(initial)) await report(initial);
    } catch (error) { status.textContent = error.message; }
  }
  async function act(action) {
    if (busy || !token || !enabled || !["start", "stop", "run", "ghost"].includes(action)) return;
    busy = true; buttons(); actionStatus.textContent = "Running…";
    try {
      const body = { scope: "isolated_test" };
      if (action === "run") {
        pending ||= crypto.randomUUID().replaceAll("-", "");
        try { storage?.setItem("inventoryiq-test-repricer-request", pending); } catch { /* Keep in memory. */ }
        body.request_id = pending;
      }
      if (action === "ghost") {
        ghostPending ||= crypto.randomUUID().replaceAll("-", "");
        try { storage?.setItem("inventoryiq-ghost-repricer-request", ghostPending); } catch { /* Keep in memory. */ }
        body.request_id = ghostPending;
      }
      const result = await read(`/api/operations/repricer/${action}`, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": token }, body: JSON.stringify(body) });
      if (action === "run" || action === "ghost") {
        validateReport(result); if (result.run.run_id !== body.request_id) invalid();
        ++reportGeneration; renderReport(result, false);
        if (action === "ghost") ghostPending = null; else pending = null;
        try { storage?.removeItem(action === "ghost" ? "inventoryiq-ghost-repricer-request" : "inventoryiq-test-repricer-request"); } catch { /* Storage is optional. */ }
        actionStatus.textContent = `${action === "ghost" ? "Ghost" : "Test run"} ${result.run.status}. Nothing changed.`;
      } else {
        if (result?.scope !== "isolated_test" || result.enabled !== (action === "start") || result.scheduler_running !== false) invalid();
        actionStatus.textContent = action === "start" ? "Enabled." : "Test decisions stopped.";
      }
      await refresh();
    } catch (error) { actionStatus.textContent = error.message; }
    finally { busy = false; buttons(); }
  }
  $("#repricer-refresh").addEventListener("click", () => { void refresh(); });
  for (const action of ["start", "stop", "run", "ghost"]) $("#repricer-" + action).addEventListener("click", () => { void act(action); });
  more.addEventListener("click", () => { if (chosen && cursor) void report(chosen, cursor); });
  void configure();
  return { configure, refresh, report, act };
}

if (typeof document !== "undefined" && document.querySelector("#repricer-decisions")) {
  bootRepricer({ document, fetch, crypto: globalThis.crypto, storage: globalThis.sessionStorage, search: location.search });
}
