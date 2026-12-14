export async function readActivityResponse(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Unavailable. Refresh to retry.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("Unavailable. Refresh to retry."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Unavailable. Refresh to retry.");
  if (!response.ok) throw new Error(typeof body.error === "string" ? body.error : "Unavailable. Refresh to retry.");
  if (!Array.isArray(body.events) || !(body.next_after === null || Number.isSafeInteger(body.next_after) && body.next_after > 0)) {
    throw new Error("Unavailable. Refresh to retry.");
  }
  const text = value => typeof value === "string";
  for (const event of body.events) {
    if (!event || !Number.isSafeInteger(event.id) || event.id < 1 ||
        !["kind", "status", "severity", "title", "summary", "occurred_at"].every(key => text(event[key])) ||
        !(event.detail === null || text(event.detail)) ||
        !(event.action_url === null || text(event.action_url)) ||
        // Drill-down fields are optional so an older server still renders.
        !(event.inventory_ids === undefined || Array.isArray(event.inventory_ids) && event.inventory_ids.every(text)) ||
        !(event.detail_lines === undefined || Array.isArray(event.detail_lines) && event.detail_lines.every(text)) ||
        !(event.next_step === undefined || event.next_step === null || text(event.next_step)) ||
        !(event.attention_action == null || (text(event.attention_action.label) &&
          (event.attention_action.path === null || text(event.attention_action.path)) &&
          (event.attention_action.status === null || text(event.attention_action.status)) &&
          ["requires_resolution", "waiting", "resolution_verified"].every(key =>
            event.attention_action[key] === undefined || typeof event.attention_action[key] === "boolean"))) ||
        !(event.read_at === undefined || event.read_at === null || text(event.read_at))) {
      throw new Error("Unavailable. Refresh to retry.");
    }
  }
  return body;
}

export function activityActionPath(value) {
  // Keep untrusted event data from creating external links or script URLs.
  return typeof value === "string" && value.startsWith("/") && !value.startsWith("//") &&
    !/[\\\u0000-\u001f\u007f]/.test(value) ? value : null;
}

function taskPath(path) {
  const url = new URL(path, "https://inventoryiq.invalid");
  url.searchParams.set("from", "attention");
  return url.pathname + url.search + url.hash;
}

const INVENTORY_ID = /^INV-(\d{6}|[1-9]\d{6,})$/;

export function inventoryPath(value) {
  return typeof value === "string" && INVENTORY_ID.test(value) ? `/stock/${value}` : null;
}

export function formatActivityTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Time unavailable" : date.toLocaleString();
}

export async function readAttention(response) {
  if (!response.ok || !(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) return null;
  let body;
  try { body = JSON.parse(await response.text()); } catch { return null; }
  if (!body || !Number.isSafeInteger(body.attention_count) || body.attention_count < 0 ||
      !Number.isSafeInteger(body.routine_count) || body.routine_count < 0) return null;
  return {
    attention: body.attention_count, routine: body.routine_count,
    reviewEnabled: body.review_enabled === true && typeof body.csrf_token === "string",
    csrf: typeof body.csrf_token === "string" ? body.csrf_token : "",
  };
}

export function bootActivity({ document, fetch: send, search = "" }) {
  const $ = selector => document.querySelector(selector);
  const list = $("#activity-list"), more = $("#activity-more"), status = $("#activity-status");
  const attentionButton = $("#activity-view-attention"), allButton = $("#activity-view-all"), routineButton = $("#activity-routine-toggle");
  let cursor = null, generation = 0, controller, counts = null;
  const initial = new URLSearchParams(search);
  const eventParam = initial.get("event");
  let eventId = initial.getAll("event").length === 1 && /^[1-9]\d{0,15}$/.test(eventParam || "") &&
    Number.isSafeInteger(Number(eventParam)) ? eventParam : "";
  let view = initial.get("view") === "attention" ? "attention" : "all";
  let showRoutine = false;
  const seen = new Set();

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function syncControls() {
    attentionButton.setAttribute("aria-pressed", String(!eventId && view === "attention"));
    allButton.setAttribute("aria-pressed", String(!eventId && view === "all"));
    routineButton.setAttribute("aria-pressed", String(showRoutine));
    routineButton.hidden = Boolean(eventId) || view === "attention";
    const badge = (node, value) => { node.textContent = value ? String(value) : ""; node.hidden = !value; };
    badge($("#activity-attention-count"), counts?.attention);
    badge($("#activity-routine-count"), counts?.routine);
  }

  async function loadCounts(current) {
    try {
      const result = await readAttention(await send("/api/activity/attention", {
        credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      }));
      if (current === generation) { counts = result; syncControls(); }
    } catch { /* The list itself remains usable without counts. */ }
  }

  async function review(event, button) {
    button.disabled = true;
    try {
      const response = await send(`/api/activity/${event.id}/review`, {
        method: "POST", credentials: "same-origin", cache: "no-store", body: "{}",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": counts?.csrf || "" },
      });
      let reply = null;
      try { reply = JSON.parse(await response.text()); } catch { /* handled below */ }
      if (!response.ok) throw new Error(reply && typeof reply.error === "string" ? reply.error : "Didn't save. Retry.");
      await refresh();
      status.textContent = `Marked reviewed. ${status.textContent}`;
    } catch (error) {
      button.disabled = false;
      status.classList.add("error");
      status.textContent = error.message || "Didn't save. Retry.";
    }
  }

  function renderEvent(event) {
    const row = element("li"), heading = element("div", "activity-heading");
    const attention = event.needs_attention === true;
    const action = event.attention_action;
    const task = attention && action?.requires_resolution === true;
    const ids = (Array.isArray(event.inventory_ids) ? event.inventory_ids : []).filter(id => inventoryPath(id));
    const product = ids.length === 1 && event.products?.[ids[0]];
    const subject = product?.product_name
      ? [product.product_name, product.size && `Size ${product.size}`].filter(Boolean).join(" · ") : "";
    const showSubjectAsTitle = task && subject && action.status;
    heading.append(element("strong", "", showSubjectAsTitle ? subject : event.title));
    if (!attention) heading.append(element("span", `activity-severity ${["warning", "error"].includes(event.severity) ? event.severity : "info"}`, event.severity));
    if (attention && action?.waiting) heading.append(element("span", "activity-state", "Waiting"));
    row.append(heading);
    if (action?.resolution_verified) row.append(element("span", "activity-state reviewed", "Resolved"));
    else if (attention && view === "all" && !eventId && !action?.waiting) row.append(element("span", "activity-state", "Needs attention"));
    else if (["failed", "needs_review"].includes(event.status) && event.read_at) row.append(element("span", "activity-state reviewed", "Reviewed"));
    const activePath = action && activityActionPath(action.path);
    if (!action?.status) row.append(element("p", "activity-summary", event.summary));
    if (!attention && !action?.status) row.append(element("small", "", `${formatActivityTime(event.occurred_at)} · ${event.kind} · ${event.status}`));
    if (activePath && subject && !showSubjectAsTitle) row.append(element("p", "activity-subject", subject));
    if (action?.status) row.append(element("p", "activity-saved-state", action.status));
    if (activePath) {
      const target = element("a", "primary activity-primary-action", action.label);
      target.href = attention ? taskPath(activePath) : activePath; row.append(target);
    }
    const stockxOrders = Array.isArray(event.stockx_orders) ? event.stockx_orders : [];
    for (const number of stockxOrders) {
      if (typeof number !== "string" || !/^[A-Za-z0-9-]{1,40}$/.test(number)) continue;
      const link = element("a", "primary activity-primary-action",
        stockxOrders.length === 1 ? "Match order to a pair" : `Match order ${number}`);
      link.href = `/stockx-order/${number}`;
      row.append(link);
    }

    const drill = element("div", "activity-drill"); drill.hidden = true;
    if (action?.status) drill.append(element("p", "activity-detail", event.summary),
      element("small", "", formatActivityTime(event.occurred_at)));
    const lines = Array.isArray(event.detail_lines) ? event.detail_lines
      : event.detail ? String(event.detail).split("\n").filter(Boolean) : [];
    if (lines.length) {
      const box = element("div", "activity-lines");
      for (const line of lines) box.append(element("p", "activity-detail", line));
      drill.append(box);
    }
    if (ids.length) {
      drill.append(element("p", "", "Affected items"));
      const box = element("div", "activity-ids");
      for (const id of ids) {
        const product = event.products?.[id];
        const label = [product?.product_name, product?.style_code, product?.size ? `Size ${product.size}` : null, id].filter(value => typeof value === "string" && value.trim()).join(" · ");
        const link = element("a", "", label); link.href = inventoryPath(id); box.append(link);
      }
      drill.append(box);
    }
    if (!action && event.next_step) drill.append(element("p", "activity-next", `Next step: ${event.next_step}`));
    const path = activityActionPath(event.action_url);
    if (!action && path) { const link = element("a", "activity-action", "Open in InventoryIQ"); link.href = path; drill.append(link); }
    if (attention && !task && counts?.reviewEnabled) {
      const button = element("button", "secondary activity-review", "Mark reviewed");
      button.type = "button"; button.addEventListener("click", () => { void review(event, button); });
      drill.append(button);
    }
    if (view === "attention" && attention && !action?.status) drill.append(element("small", "", formatActivityTime(event.occurred_at)));
    if (drill.children.length) {
      const label = action && !activePath ? action.label : attention && !activePath ? "Review details" : "Details";
      const toggle = element("button", "text-button activity-toggle", label);
      drill.hidden = !eventId || Boolean(activePath);
      toggle.type = "button"; toggle.setAttribute("aria-expanded", String(!drill.hidden));
      toggle.addEventListener("click", () => {
        drill.hidden = !drill.hidden;
        toggle.setAttribute("aria-expanded", String(!drill.hidden));
        toggle.textContent = drill.hidden ? label : "Hide details";
      });
      row.append(toggle, drill);
    }
    return row;
  }

  async function refresh(append = false) {
    const current = ++generation;
    controller?.abort(); controller = new AbortController();
    const activeController = controller;
    const timeout = setTimeout(() => activeController.abort(), 20_000);
    more.hidden = true;
    status.textContent = "Loading activity…";
    status.classList.remove("error");
    try {
      // Counts first: they carry the review token and routine count used to render the list.
      if (!append) await loadCounts(current);
      if (current !== generation) return;
      const params = new URLSearchParams(eventId ? { event: eventId } : {
        limit: "50", view, ...(view === "all" ? { routine: showRoutine ? "1" : "0" } : {}),
        ...(append && cursor ? { after: String(cursor) } : {}),
      });
      const result = await readActivityResponse(await send(`/api/activity?${params}`, {
        credentials: "same-origin", cache: "no-store", signal: activeController.signal,
        headers: { "X-Scan-Request": "1" },
      }));
      if (current !== generation) return;
      // Preserve the last successful history and cursor during a failed read.
      if (!append) { cursor = null; seen.clear(); list.replaceChildren(); }
      for (const event of result.events) {
        if (seen.has(event.id)) continue;
        seen.add(event.id);
        list.append(renderEvent(event));
      }
      cursor = result.next_after;
      more.hidden = cursor === null;
      // The status line already says when nothing is shown; one message is enough.
      $("#activity-empty").hidden = true;
      status.textContent = seen.size === 0
        ? (eventId ? "This activity item is unavailable." : view === "attention" ? "Nothing needs your attention." : counts?.routine && !showRoutine
          ? "Only routine updates — tap Show routine." : "No recorded activity yet.")
        : eventId || view === "attention" ? "" : `${seen.size} event${seen.size === 1 ? "" : "s"} shown.`;
    } catch (error) {
      if (current !== generation) return;
      status.classList.add("error");
      status.textContent = error.name === "AbortError" ? "Timed out. Refresh to retry." : error.message;
      $("#activity-empty").hidden = true;
      more.hidden = cursor === null;
    } finally { clearTimeout(timeout); }
  }

  const choose = next => {
    if (eventId || next !== view) {
      eventId = ""; view = next; syncControls(); void refresh();
    }
  };
  attentionButton.addEventListener("click", () => choose("attention"));
  allButton.addEventListener("click", () => choose("all"));
  routineButton.addEventListener("click", () => { showRoutine = !showRoutine; syncControls(); void refresh(); });
  $("#activity-refresh").addEventListener("click", () => { void refresh(); });
  more.addEventListener("click", () => { if (cursor) void refresh(true); });
  document.defaultView?.addEventListener("pageshow", event => {
    if (event.persisted && (eventId || view === "attention")) void refresh();
  });
  syncControls();
  void refresh();
  return { refresh };
}

if (typeof document !== "undefined" && document.querySelector("#activity-list")) bootActivity({ document, fetch, search: location.search });
