const count = value => Number.isSafeInteger(value) && value >= 0;
const nullableString = value => value === null || typeof value === "string";

export async function readOperationsResponse(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Unavailable. Refresh to retry.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Unavailable. Refresh to retry."); }
  if (!response.ok) throw new Error("Unavailable. Refresh to retry.");
  const invalid = () => { throw new Error("Unavailable. Refresh to retry."); };
  if (!body || body.read_only !== true || typeof body.captured_at !== "string") invalid();
  const sheet = body.sheet_sync, repricer = body.repricer;
  for (const section of [sheet, repricer]) {
    if (!section || typeof section.available !== "boolean" || (!section.available && typeof section.message !== "string")) invalid();
  }
  if (sheet.available && (!sheet.counts || !["synced", "pending", "retry_pending", "unknown"].every(key => count(sheet.counts[key])) ||
      !Array.isArray(sheet.pending_ids) || sheet.pending_ids.length > 20 ||
      !sheet.pending_ids.every(id => typeof id === "string" && id.length <= 100 && /^INV-(?:\d{6}|[1-9]\d{6,})$/.test(id) && !/^INV-0+$/.test(id)) ||
      typeof sheet.more_pending !== "boolean")) invalid();
  if (repricer.available) {
    if (![true, false, null].includes(repricer.enabled) || !nullableString(repricer.changed_at) ||
        !Array.isArray(repricer.runs) || repricer.runs.length > 10) invalid();
    for (const run of repricer.runs) {
      if (!run || !nullableString(run.run_id) || !nullableString(run.started_at) || !nullableString(run.finished_at) ||
          !["completed", "failed", "skipped", "preview", "unknown"].includes(run.status) ||
          !["live", "shadow", "unknown"].includes(run.mode) || !(run.requests_made === null || count(run.requests_made)) ||
          !(run.report === null || run.report && ["decisions", "would_lower", "held", "flagged", "unresolved_live"].every(key => count(run.report[key])))) invalid();
    }
  }
  return body;
}

function time(value) {
  if (!value) return "Time unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Time unavailable" : date.toLocaleString();
}

export function bootOperations({ document, fetch: send }) {
  const $ = selector => document.querySelector(selector);
  const status = $("#operations-status"), pending = $("#operations-pending"), runs = $("#operations-runs");
  const sheetTitle = $("#operations-sheet-title");
  let generation = 0, controller;

  async function refresh() {
    const current = ++generation;
    controller?.abort(); controller = new AbortController();
    const active = controller, timeout = setTimeout(() => active.abort(), 20_000);
    status.textContent = "Loading stored status…";
    status.classList.remove("error");
    try {
      const result = await readOperationsResponse(await send("/api/operations", {
        method: "GET", credentials: "same-origin", cache: "no-store", signal: active.signal,
      }));
      if (current !== generation) return;
      pending.replaceChildren(); runs.replaceChildren();
      const sheet = result.sheet_sync, repricer = result.repricer;
      if (sheetTitle) sheetTitle.hidden = !sheet.available || !(sheet.pending_ids.length || sheet.more_pending);
      if (sheet.available) {
        const c = sheet.counts;
        const totals = [[c.pending, "pending"], [c.retry_pending, "awaiting retry"], [c.synced, "synced"], [c.unknown, "unknown"]]
          .filter(([count]) => count > 0).map(([count, label]) => `${count} ${label}`);
        $("#operations-sync-status").textContent = totals.join(" · ") || "No inventory recorded.";
        for (const id of sheet.pending_ids) {
          const item = document.createElement("li"), link = document.createElement("a");
          const product = sheet.products?.[id];
          link.textContent = product?.product_name
            ? [product.product_name, product.size ? `Size ${product.size}` : "", product.style_code].filter(Boolean).join(" · ")
            : "Unknown product";
          link.href = `/operations?resolve=${encodeURIComponent(id)}`;
          const detail = document.createElement("small"); detail.textContent = id;
          link.append(detail);
          item.append(link); pending.append(item);
        }
        if (sheet.more_pending) {
          const item = document.createElement("li"); item.textContent = "More items need review — see Inventory."; pending.append(item);
        }
      } else $("#operations-sync-status").textContent = sheet.message;
      if (repricer.available) {
        const state = repricer.enabled === null ? "Unknown" : repricer.enabled ? "Enabled" : "Stopped";
        $("#operations-repricer-status").textContent = `${state}.${repricer.runs.length ? " Recent results below." : " No recorded runs."}`;
        for (const run of repricer.runs) {
          const item = document.createElement("li"), heading = document.createElement("strong"), summary = document.createElement("p"), detail = document.createElement("p");
          heading.textContent = `${run.mode === "shadow" ? "Ghost" : run.mode === "live" ? "Active" : "Repricer"} · ${time(run.started_at)}`;
          summary.textContent = run.status.replaceAll("_", " ");
          const report = run.report;
          detail.textContent = report ? `${report.decisions} decisions · ${report.would_lower} would lower · ${report.held} held · ${report.flagged} flagged · ${report.unresolved_live} unresolved price changes` : "No decisions yet.";
          item.append(heading, summary, detail); runs.append(item);
        }
      } else $("#operations-repricer-status").textContent = repricer.message;
      status.textContent = `Updated ${time(result.captured_at)}`;
    } catch (error) {
      if (current !== generation) return;
      status.classList.add("error");
      status.textContent = `${error.name === "AbortError" ? "Timed out. Refresh to retry." : error.message} Previously loaded information may be outdated.`;
    } finally { clearTimeout(timeout); }
  }

  $("#operations-refresh").addEventListener("click", () => { void refresh(); });
  void refresh();
  return { refresh };
}

async function previewReply(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!response.ok || !(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Preview unavailable.");
  }
  try { return JSON.parse(await response.text()); }
  catch { throw new Error("Preview failed."); }
}

export function bootRepricerPreview({ document, fetch: send, refresh = async () => {} }) {
  const button = document.querySelector("#repricer-preview-start");
  const controls = document.querySelector("#repricer-preview-controls");
  const status = document.querySelector("#repricer-preview-status");
  let token = null, busy = false;
  async function configure() {
    button.disabled = true; controls.hidden = true;
    try {
      const body = await previewReply(await send("/api/operations/repricer-preview/config", {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      }));
      if (body?.enabled === false) return;
      if (body?.enabled !== true || body.scope !== "isolated_test" || body.mode !== "shadow" ||
          typeof body.csrf_token !== "string" || !/^[A-Za-z0-9_-]{40,100}$/.test(body.csrf_token)) {
        throw new Error("Preview unavailable. Reload.");
      }
      token = body.csrf_token; controls.hidden = false; button.disabled = false;
      status.textContent = "Test preview — no prices change.";
    } catch (error) { status.textContent = error.message; status.classList.add("error"); }
  }
  async function preview() {
    if (busy || !token) return;
    busy = true; button.disabled = true; status.classList.remove("error");
    status.textContent = "Checking…";
    try {
      const body = await previewReply(await send("/api/operations/repricer-preview", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": token },
        body: JSON.stringify({ scope: "isolated_test" }),
      }));
      const summary = body?.summary;
      if (body?.scope !== "isolated_test" || body.mode !== "shadow" || body.prices_changed !== false ||
          !summary || !["decisions", "would_lower", "held", "flagged", "market_errors", "payout_errors", "requests_made"].every(key => count(summary[key]))) {
        throw new Error("Preview failed.");
      }
      status.textContent = `${summary.decisions} decisions · ${summary.would_lower} would lower · ${summary.held} held · ${summary.flagged} flagged · ${summary.market_errors + summary.payout_errors} read errors (test, no prices changed)`;
      await refresh();
    } catch (error) { status.textContent = error.message; status.classList.add("error"); }
    finally { busy = false; button.disabled = false; }
  }
  button.addEventListener("click", () => { void preview(); });
  void configure();
  return { configure, preview };
}

if (typeof document !== "undefined" && document.querySelector("#operations-runs")) {
  const operations = bootOperations({ document, fetch });
  if (document.querySelector("#repricer-preview-start")) bootRepricerPreview({ document, fetch, refresh: operations.refresh });
}
