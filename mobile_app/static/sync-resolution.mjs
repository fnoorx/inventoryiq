import { productLabel } from "./product-picker.mjs";
import { showAnswers } from "./guided-form.mjs";

const REQUEST = /^[a-f0-9]{32}$/, ID = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const text = value => value == null || value === "" ? "Blank" : String(value);
const PURCHASE_COSTS = new Set(["price_paid", "total_cost"]);

export function bootSyncResolution({ document, send = fetch, storage = sessionStorage } = {}) {
  const $ = selector => document.querySelector(selector), input = $("#resolution-product");
  if (!input) return;
  const status = $("#resolution-status"), body = $("#resolution-body"), list = $("#resolution-fields");
  const panel = $("#resolution-review"), confirmation = $("#resolution-confirm"), recover = $("#resolution-recover");
  let config, unit, fields = [], review, pending, busy = false, generation = 0, linkConfig, linkReview, retryConfig, retryReview;
  let retryRequestId;
  let chosenButton;
  const KEY = "inventoryiq-sync-resolution", LINK_KEY = "inventoryiq-manual-listing-link", RETRY_KEY = "inventoryiq-issue-sheet-retry";
  function remember(key, value) { storage.setItem(key, JSON.stringify(value)); }
  function saved(key) { try { return JSON.parse(storage.getItem(key) || "null"); } catch { return null; } }
  async function call(path, data, csrf = config?.csrf_token) {
    const headers = { "X-Scan-Request": "1" };
    if (data) Object.assign(headers, { "Content-Type": "application/json", "X-CSRF-Token": csrf });
    const response = await send(path, { method: data ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
      headers, body: data ? JSON.stringify(data) : undefined });
    if (response.status === 401) throw new Error("Signed out. Sign in again.");
    if (!(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("No reply. Tap Check if it saved.");
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(result.error || "Didn't work. Try again.");
      error.status = response.status;
      throw error;
    }
    return result;
  }
  function message(value) { status.textContent = value; }
  function clearReview() { review = null; panel.hidden = true; $("#resolution-acknowledge").checked = false; }
  function renderIssues() {
    list.replaceChildren();
    const differingCosts = fields.filter(field => field.different && PURCHASE_COSTS.has(field.field));
    for (const field of fields.filter(field => field.different || field.pending)) {
      const issue = document.createElement("details"), title = document.createElement("summary"), options = document.createElement("div");
      issue.className = "resolution-issue";
      issue.open = !list.children.length;
      title.textContent = field.label;
      options.className = "resolution-values";
      const sheetGroup = PURCHASE_COSTS.has(field.field) ? [...new Set([field, ...differingCosts])] : [field];
      const blocked = sheetGroup.find(value => value.sheet_allowed !== true);
      for (const [source, label] of [["app", "App"], ["sheet", "Sheet"]]) {
        const button = document.createElement("button"), name = document.createElement("small"), value = document.createElement("strong");
        button.className = "secondary"; button.type = "button";
        button.setAttribute("aria-label", `Use ${label} value for ${field.label}`);
        name.textContent = label; value.textContent = text(field[`${source}_value`]);
        button.disabled = source === "sheet" && Boolean(blocked);
        button.append(name, value);
        button.addEventListener("click", () => void choose(source, source === "app" ? [field] : sheetGroup, button));
        options.append(button);
      }
      issue.append(title, options);
      if (blocked?.reason || (!blocked && sheetGroup.length > 1)) {
        const note = document.createElement("p");
        note.className = "small-note";
        note.textContent = blocked?.reason || "Using Sheet values reviews both purchase amounts together.";
        issue.append(note);
      }
      list.append(issue);
    }
  }
  async function inspect(id = input.value) {
    if (!ID.test(id) || (!config?.enabled && !retryConfig?.enabled && !linkConfig?.enabled)) return;
    const current = ++generation;
    clearReview(); list.hidden = true; message(config?.enabled ? "Comparing…" : "Loading pair…");
    try {
      const result = await call(config?.enabled ? `/api/sync-resolution/inspect/${id}` : `/api/stock/${id}`);
      if (current !== generation) return;
      if (config?.enabled && !Array.isArray(result.fields)) throw new Error("Couldn't compare. Refresh and retry.");
      if (!config?.enabled && result.unit?.inventory_id !== id) throw new Error("Couldn’t load this pair.");
      unit = result.product || result.unit || { inventory_id: id };
      $("#resolution-name").textContent = productLabel(unit);
      $("#resolution-detail").href = `/stock/${id}`;
      fields = result.fields || [];
      renderIssues();
      list.hidden = list.children.length === 0;
      $("#resolution-match").textContent = config?.enabled && list.hidden ? "App and Sheet values match." : "";
      $("#resolution-picker").hidden = true;
      body.hidden = false; message("");
    } catch (error) {
      if (current === generation) {
        fields = []; list.replaceChildren(); list.hidden = true; body.hidden = false; message(error.message);
        $("#resolution-match").textContent = "";
        $("#resolution-detail").href = `/stock/${id}`;
        try { const detail = await call(`/api/stock/${id}`); if (current === generation) { unit = detail.unit; $("#resolution-name").textContent = productLabel(unit); } } catch { /* retain selected name if details are unavailable */ }
      }
    }
  }
  async function choose(source, chosen, button) {
    if (busy) return;
    chosenButton = button;
    busy = true; clearReview(); const current = generation;
    message("Preparing change…");
    try {
      const result = await call("/api/sync-resolution/review", { scope: config.scope, inventory_id: input.value,
        choices: Object.fromEntries(chosen.map(field => [field.field, source])) });
      if (current !== generation) return;
      if (typeof result.review_token !== "string" || !Array.isArray(result.fields) ||
          result.fields.length !== chosen.length || !chosen.every(field => result.fields.some(entry => entry.field === field.field))) {
        throw new Error("Couldn’t review this change. Try again.");
      }
      review = result;
      showAnswers($("#resolution-changes"), review.fields.map(field => [
        field.label, source === "app" ? `${text(field.sheet_value)} → ${text(field.app_value)}`
          : `${text(field.app_value)} → ${text(field.sheet_value)}`,
      ]));
      $("#resolution-warning").textContent = (review.warnings || []).join(" ");
      $("#resolution-acknowledge-label").hidden = review.requires_listing_acknowledgement !== true;
      confirmation.textContent = source === "app" ? "Update Sheet" : "Update app";
      $("#resolution-change-title").textContent = source === "app" ? "Review Sheet update" : "Review app update";
      list.hidden = true; panel.hidden = false; message("");
      const target = review.requires_listing_acknowledgement ? $("#resolution-acknowledge") : confirmation;
      target.focus();
    } catch (error) { if (current === generation) message(error.message); }
    finally { busy = false; }
  }
  async function confirm() {
    if (busy || !review) return;
    if (review.requires_listing_acknowledgement && !$("#resolution-acknowledge").checked) { message("Tick the box to continue."); return; }
    busy = true; confirmation.disabled = true;
    try {
      pending = { scope: config.scope, request_id: crypto.randomUUID().replaceAll("-", ""),
        review_token: review.review_token, acknowledge_listing_risk: review.requires_listing_acknowledgement === true };
      remember(KEY, pending); recover.hidden = false;
      const result = await call("/api/sync-resolution/confirm", pending);
      if (!REQUEST.test(result.request_id || "") || result.status !== "completed") throw new Error("Tap Check if it saved first.");
      storage.removeItem(KEY); pending = null; recover.hidden = true;
      await inspect(); message("Saved.");
    } catch (error) { message(error.message); }
    finally { busy = false; confirmation.disabled = false; }
  }
  async function recoverRepair() {
    const request = saved(KEY);
    if (busy || !REQUEST.test(request?.request_id || "")) return;
    busy = true;
    try {
      const result = await call(`/api/sync-resolution/requests/${request.request_id}`);
      if (result.status === "completed") { storage.removeItem(KEY); recover.hidden = true; message("Fixed."); await inspect(); }
      else if (result.status === "started") { review = null; message("Saved, not yet verified. Tap Check if it saved.");
        const resume = document.createElement("button"); resume.type = "button"; resume.className = "secondary"; resume.textContent = "Resume saved repair";
        resume.addEventListener("click", async () => { try { await call("/api/sync-resolution/confirm", request); storage.removeItem(KEY); resume.remove(); recover.hidden = true; await inspect(); } catch (error) { message(error.message); } });
        status.append(resume); }
      else message("Needs review. Check the product before retrying.");
    } catch (error) { message(error.message); }
    finally { busy = false; }
  }
  async function reviewLink() {
    if (busy || !linkConfig || !ID.test(input.value)) return;
    busy = true; linkReview = null; const current = generation; $("#manual-link-review-panel").hidden = true;
    try {
      linkReview = await call("/api/operations/listing-links/review", { scope: "business", inventory_id: input.value,
        listing_id: $("#manual-link-listing").value.trim() }, linkConfig.csrf_token);
      if (current !== generation) { linkReview = null; return; }
      $("#manual-link-summary").textContent = `${productLabel(unit)}: connect listing ${linkReview.listing_id}. ` +
        (linkReview.changes || []).map(change => `${change.field.replaceAll("_", " ")}: ${text(change.old_value)} → ${text(change.new_value)}`).join("; ");
      $("#manual-link-review-panel").hidden = false; $("#manual-link-status").textContent = "Check the links first.";
    } catch (error) { $("#manual-link-status").textContent = error.message; }
    finally { busy = false; }
  }
  async function confirmLink() {
    if (busy || !linkReview) return;
    busy = true;
    try {
      const request = { scope: "business", request_id: crypto.randomUUID().replaceAll("-", ""),
        inventory_id: linkReview.inventory_id, listing_id: linkReview.listing_id, review_token: linkReview.review_token };
      remember(LINK_KEY, request); $("#manual-link-check").hidden = false;
      const result = await call("/api/operations/listing-links/confirm", request, linkConfig.csrf_token);
      $("#manual-link-status").textContent = result.summary || `Listing link ${result.status.replaceAll("_", " ")}.`;
      if (result.status !== "started") { storage.removeItem(LINK_KEY); $("#manual-link-check").hidden = true; }
      $("#manual-link-review-panel").hidden = true; linkReview = null; await inspect();
    } catch (error) { $("#manual-link-status").textContent = error.message; }
    finally { busy = false; }
  }
  input.addEventListener("change", () => { linkReview = retryReview = null; $("#resolution-retry-confirm").hidden = true; $("#manual-link-review-panel").hidden = true; void inspect(); });
  input.addEventListener("input", () => { if (!input.value) { ++generation; body.hidden = true; clearReview(); } });
  $("#resolution-change-product").addEventListener("click", () => {
    $("#resolution-picker").hidden = false;
    const search = $("#resolution-product-search") || input;
    search.focus();
    search.select();
  });
  confirmation.addEventListener("click", () => void confirm());
  $("#resolution-cancel").addEventListener("click", () => {
    if (busy) return;
    clearReview(); list.hidden = false; message(""); chosenButton?.focus();
  });
  recover.addEventListener("click", () => void recoverRepair());
  $("#resolution-price-exception").addEventListener("click", () => {
    const target = $("#exception-product"), root = $("#price-exception");
    if (!ID.test(input.value) || !target || root.hidden) { message("One-time price not available for this product."); return; }
    root.dispatchEvent(new CustomEvent("exception-product", { detail: { ...unit, inventory_id: input.value } }));
  });
  $("#manual-link-review").addEventListener("click", () => void reviewLink());
  $("#manual-link-confirm").addEventListener("click", () => void confirmLink());
  $("#manual-link-listing").addEventListener("input", () => { linkReview = null; $("#manual-link-review-panel").hidden = true; });
  $("#manual-link-check").addEventListener("click", async () => {
    const request = saved(LINK_KEY); if (!REQUEST.test(request?.request_id || "")) return;
    try { const result = await call(`/api/operations/listing-links/requests/${request.request_id}`); $("#manual-link-status").textContent = result.summary || result.status; }
    catch (error) { $("#manual-link-status").textContent = error.message; }
  });
  async function prepareRetry() {
    if (busy || !retryConfig?.enabled || !ID.test(input.value) || unit?.inventory_id !== input.value) return;
    busy = true; retryReview = null; retryRequestId = null;
    const current = generation; $("#resolution-retry-confirm").hidden = true;
    try {
      const prior = saved(RETRY_KEY);
      if (REQUEST.test(prior?.request_id || "")) {
        try {
          const result = await call(`/api/operations/sheet-retry/${prior.request_id}`);
          if (current !== generation) return;
          if (result.request_id !== prior.request_id) throw new Error("Couldn’t verify the saved retry.");
          if (["running", "started", "needs_review"].includes(result.status) ||
              (result.status === "succeeded" && prior.inventory_id === input.value)) {
            $("#resolution-retry-status").textContent = result.summary || ({ succeeded: "Sheet update saved.",
              needs_review: "Check the saved retry before starting another.", running: "Sheet update still running." })[result.status] ||
              "Sheet update still running.";
            if (result.status === "succeeded") { storage.removeItem(RETRY_KEY); $("#resolution-retry-check").hidden = true; }
            return;
          }
          if (!["succeeded", "failed", "skipped"].includes(result.status)) throw new Error("Couldn’t verify the saved retry.");
        } catch (error) {
          if (error.status !== 404) throw error;
          if (prior.inventory_id === input.value) retryRequestId = prior.request_id;
        }
        if (current !== generation) return;
        if (!retryRequestId) { storage.removeItem(RETRY_KEY); $("#resolution-retry-check").hidden = true; }
      }
      const next = await call("/api/operations/sheet-retry/review", { scope: "business", inventory_id: input.value }, retryConfig.csrf_token);
      if (current !== generation) return;
      if (next.inventory_id !== input.value || typeof next.review_token !== "string") throw new Error("Couldn’t verify this retry review.");
      retryReview = next;
      $("#resolution-retry-status").textContent = "Review this pair’s pending Sheet update.";
      $("#resolution-retry-confirm").hidden = false;
    } catch (error) { $("#resolution-retry-status").textContent = error.message; }
    finally { busy = false; }
  }
  $("#resolution-retry-review").addEventListener("click", () => void prepareRetry());
  $("#resolution-retry-confirm").addEventListener("click", async () => {
    if (busy || !retryReview) return; busy = true;
    try {
      const request = { scope: "business", request_id: retryRequestId || crypto.randomUUID().replaceAll("-", ""),
        inventory_id: retryReview.inventory_id, review_token: retryReview.review_token };
      remember(RETRY_KEY, request); $("#resolution-retry-check").hidden = false; $("#resolution-retry-confirm").hidden = true;
      const result = await call("/api/operations/sheet-retry/confirm", request, retryConfig.csrf_token);
      if (result.request_id !== request.request_id) throw new Error("Check the saved retry status.");
      $("#resolution-retry-status").textContent = result.summary || result.status;
      if (["succeeded", "failed", "skipped"].includes(result.status)) {
        storage.removeItem(RETRY_KEY); $("#resolution-retry-check").hidden = true;
      }
      await inspect();
    } catch (error) { $("#resolution-retry-status").textContent = error.message; }
    finally { busy = false; }
  });
  $("#resolution-retry-check").addEventListener("click", async () => {
    const request = saved(RETRY_KEY); if (!REQUEST.test(request?.request_id || "")) return;
    try { const result = await call(`/api/operations/sheet-retry/${request.request_id}`); $("#resolution-retry-status").textContent = result.summary || result.status; }
    catch (error) { $("#resolution-retry-status").textContent = error.message; }
  });
  void (async () => {
    try {
      const params = new URLSearchParams(globalThis.location.search);
      const retryId = params.get("retry"), id = retryId || params.get("resolve");
      const resolver = $("#resolve-product");
      if (resolver && (ID.test(id || "") || [KEY, LINK_KEY, RETRY_KEY].some(key => REQUEST.test(saved(key)?.request_id || "")))) {
        resolver.open = true;
      }
      try { config = await call("/api/sync-resolution/config"); } catch { /* Comparison is optional. */ }
      recover.hidden = !config?.enabled || !saved(KEY);
      try { linkConfig = await call("/api/operations/listing-links/config"); $("#manual-link-controls").hidden = linkConfig.enabled !== true; $("#manual-link-check").hidden = !saved(LINK_KEY); } catch { /* other issue repairs remain available */ }
      try { retryConfig = await call("/api/operations/sheet-retry/config"); $("#resolution-retry-controls").hidden = retryConfig.enabled !== true; $("#resolution-retry-check").hidden = !saved(RETRY_KEY); } catch { /* comparison remains available */ }
      if (!config?.enabled && !linkConfig?.enabled && !retryConfig?.enabled) { message("Not available here."); return; }
      if (ID.test(id || "")) {
        input.value = id; await inspect(id);
        if (retryId) {
          await prepareRetry();
          $("#resolution-retry-controls").scrollIntoView({ block: "nearest" });
        } else (list.hidden ? body : list).scrollIntoView({ block: "nearest" });
      }
    } catch (error) { message(error.message); }
  })();
}

if (typeof document !== "undefined") bootSyncResolution({ document });
