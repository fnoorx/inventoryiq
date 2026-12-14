import { guideForm, showAnswers } from "./guided-form.mjs";

const FIELD_LABELS = {
  product_name: "Product", style_code: "Style", size: "Size", item_type: "Item type",
  status: "Status", location: "Location", purchase_date: "Purchase date", price_paid: "Price paid",
  total_cost: "Final cost", receipt_reference: "Receipt reference", sale_date: "Sale date",
  platform: "Selling platform", payout: "Payout (net received)", order_number: "Order number",
  stockx_listing_id: "StockX listing ID", stockx_product_id: "StockX product ID",
  stockx_variant_id: "StockX variant ID", floor_override: "Minimum payout (floor)",
  repricer_blocked: "Repricer blocked", repricer_block_reason: "Repricer block reason",
};
const ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const validId = value => typeof value === "string" && value.length <= 100 && ID.test(value) && !/^INV-0+$/.test(value);
const storedDateToISO = value => {
  if (typeof value !== "string") return "";
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const match = value.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
  if (!match) return "";
  const [, month, day, year] = match, date = new Date(Date.UTC(Number(year), Number(month) - 1, Number(day)));
  if (date.getUTCFullYear() !== Number(year) || date.getUTCMonth() !== Number(month) - 1 || date.getUTCDate() !== Number(day)) return "";
  return `${year}-${month.padStart(2, "0")}-${day.padStart(2, "0")}`;
};

const SOLD = "Sold";
const SALE_FIELDS = ["sale_date", "payout", "platform", "order_number"];
const DATE_FIELDS = ["purchase_date", "sale_date"];
const MONEY_FIELDS = ["price_paid", "total_cost", "payout", "floor_override"];
const profitText = value => value == null ? "unknown" : `CAD ${value}`;
const validProfit = value => value === null || (typeof value === "string" && /^-?\d{1,12}\.\d{2}$/.test(value));
const shortText = value => typeof value === "string" && value.length > 0 && value.length <= 180;

async function readReply(response) {
  const fail = (message, status) => { const error = new Error(message); error.status = status; throw error; };
  if (response.status === 401) fail("Sign-in expired. Reload and sign in again.", 401);
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) throw new Error("The server reply was unavailable. Retry when connected.");
  let body;
  try { body = JSON.parse(await response.text()); } catch { throw new Error("The server reply could not be read. Retry when connected."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Invalid server reply. Retry when connected.");
  if (!response.ok) {
    const safeReason = [400, 409].includes(response.status) && typeof body.error === "string"
      ? body.error.replace(/[\r\n\u0000-\u001f]/g, " ").slice(0, 180) : "";
    fail(response.status === 503 ? "Edit service is temporarily unavailable."
      : safeReason || "The edit could not be completed. Review the saved unit and retry.", response.status);
  }
  return body;
}

function mapValues(value, fields) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const result = {};
  for (const field of fields) {
    if (!(field in value)) return null;
    result[field] = value[field] == null ? "" : String(value[field]);
  }
  return result;
}

export function bootInventoryEdit({ document, fetch: send, location = globalThis.location,
  sessionStorage = globalThis.sessionStorage, uuid = () => globalThis.crypto.randomUUID().replaceAll("-", "") }) {
  const $ = selector => document.querySelector(selector);
  const root = $("#inventory-edit");
  if (!root) return {};
  const inventoryId = (location?.pathname || "").split("/")[2];
  const storageKey = `inventory-edit-v1:${inventoryId}`;
  let scope = null, fields = [], statuses = [], csrfToken = "", generation = 0, configReady = false, reviewed = null, undoReviewed = null, originalValues = null;
  let fieldLabels = {};
  let persisted = null, saveBusy = false, undoBusy = false, reviewBusy = false;
  const form = $("#edit-form"), selected = new Set();
  const dialog = form?.ownerDocument && $("#quick-edit-dialog");
  let directField = "";
  const guided = guideForm(form, {
    paused: () => saveBusy || reviewBusy,
    available: step => {
      if (step.dataset.field) return selected.size > 0 && editingField(step.dataset.field);
      if (step.id === "edit-question-picker" || step.id === "edit-question-summary") return !directField;
      return true;
    },
    validateStep(step) {
      if (step.id === "edit-question-picker" && !selected.size) return "Choose at least one field to correct.";
    },
    onStep(step) {
      if (step.id === "edit-question-summary") {
        showAnswers(step.querySelector("dl"), Object.entries(formChanges()).map(([field, value]) => [FIELD_LABELS[field], value || "Blank"]));
      }
    },
  });
  const syncPanel = () => {
    if (!configReady) return;
    root.hidden = !($("#edit-status").textContent || ["#edit-form", "#edit-review", "#edit-recovery", "#edit-undo"].some(id => !$(id).hidden));
  };
  const status = (message, error = false) => {
    $("#edit-status").textContent = message;
    $("#edit-status").classList.toggle("error", error);
    syncPanel();
  };
  const persist = () => {
    try { sessionStorage.setItem(storageKey, JSON.stringify(persisted)); return true; }
    catch { status("Browser storage is off, so saving is blocked.", true); return false; }
  };
  const clearReview = () => { reviewed = null; $("#edit-review").hidden = true; $("#edit-unsafe").hidden = true; $("#edit-unsafe-ack").checked = false; };
  const request = async (path, body = null) => {
    const headers = { "X-Scan-Request": "1" };
    if (body) Object.assign(headers, { "Content-Type": "application/json", "X-Scan-Request": "1", "X-CSRF-Token": csrfToken });
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 20_000);
    try {
      return await readReply(await send(path, { method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
        headers, body: body ? JSON.stringify(body) : undefined, signal: controller.signal }));
    } catch (error) {
      if (error.name === "AbortError") throw new Error("Request timed out. Check the saved request before retrying.");
      throw error;
    } finally { clearTimeout(timeout); }
  };
  const lookupRequest = async requestId => {
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 20_000);
    try {
      const response = await send(`/api/inventory-edits/requests/${encodeURIComponent(requestId)}`, {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" }, signal: controller.signal,
      });
      if (response.status === 404) return null;
      return await readReply(response);
    } catch (error) {
      if (error.name === "AbortError") throw new Error("Request check timed out. Check again before retrying.");
      throw error;
    } finally { clearTimeout(timeout); }
  };
  function showDifferences(container, before, after) {
    container.replaceChildren();
    for (const field of fields) {
      const oldValue = before[field] == null ? "" : String(before[field]);
      const newValue = after[field] == null ? "" : String(after[field]);
      if (oldValue === newValue) continue;
      const row = document.createElement("div"), title = document.createElement("strong"), values = document.createElement("p");
      title.textContent = FIELD_LABELS[field] || field;
      values.textContent = `Before: ${oldValue || "(blank)"}  →  After: ${newValue || "(blank)"}`;
      row.append(title, values); container.append(row);
    }
    if (!container.children.length) {
      const empty = document.createElement("p"); empty.textContent = "No field differences."; container.append(empty);
    }
  }
  function renderWarnings(warnings) {
    const host = $("#edit-warnings"); host.replaceChildren();
    if (!Array.isArray(warnings) || warnings.length > 10 || !warnings.every(value => typeof value === "string" && value.length <= 180)) return false;
    for (const warning of warnings) {
      const item = document.createElement("p"); item.textContent = warning; host.append(item);
    }
    return true;
  }
  function renderFields(values) {
    const host = $("#edit-fields"); host.replaceChildren(); fieldLabels = {};
    const order = ["status", ...fields.filter(field => field !== "status" && !SALE_FIELDS.includes(field)), ...SALE_FIELDS]
      .filter(field => fields.includes(field));
    for (const field of order) {
      const label = document.createElement("label"), text = document.createElement("span");
      const current = values[field] == null ? "" : String(values[field]);
      let input;
      if (field === "status" && statuses.length) {
        input = document.createElement("select");
        for (const value of statuses.includes(current) ? statuses : [current, ...statuses]) {
          const option = document.createElement("option"); option.value = value; option.textContent = value; input.append(option);
        }
      } else {
        input = document.createElement("input");
        input.type = DATE_FIELDS.includes(field) ? "date" : "text"; input.maxLength = 500;
        if (MONEY_FIELDS.includes(field)) input.inputMode = "decimal";
      }
      text.textContent = FIELD_LABELS[field] || field;
      input.name = field;
      input.value = DATE_FIELDS.includes(field) ? storedDateToISO(values[field]) : current;
      if (guided) {
        label.dataset.question = "";
        label.dataset.field = field;
        text.className = "question-title";
        if (input.tagName === "SELECT") input.dataset.choices = "";
        if (input.tagName === "INPUT") input.enterKeyHint = "next";
      }
      label.hidden = false; label.append(text, input); host.append(label); fieldLabels[field] = label;
    }
    syncSaleFields();
    if (guided) {
      selected.clear();
      $("#edit-question-options").replaceChildren(...order.filter(field =>
        !SALE_FIELDS.includes(field) || !fieldLabels[field].hidden).map(field => {
        const label = document.createElement("label"), checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.addEventListener("change", () => {
          if (checkbox.checked) selected.add(field);
          else {
            selected.delete(field);
            fieldLabels[field].querySelector("input, select").value = originalValues[field];
          }
          syncSaleFields(); guided.refresh();
        });
        label.append(checkbox, document.createTextNode(FIELD_LABELS[field]));
        return label;
      }));
    }
  }
  const fieldValue = field => $("#edit-fields").querySelector(`[name="${field}"]`)?.value ?? "";
  function editingField(field) {
    return selected.has(field) || (SALE_FIELDS.includes(field) && selected.has("status") &&
      originalValues?.status !== SOLD && fieldValue("status") === SOLD);
  }
  // Sale details appear only for Sold; an order number only for a new sale.
  function syncSaleFields() {
    if (!fields.includes("status")) return;
    const sold = fieldValue("status") === SOLD, newSale = sold && originalValues?.status !== SOLD;
    for (const field of SALE_FIELDS) {
      if (!fieldLabels[field]) continue;
      fieldLabels[field].hidden = field === "order_number" ? !newSale : !sold;
      if (guided) fieldLabels[field].querySelector("input").required = newSale && field !== "order_number";
    }
  }
  const formChanges = () => Object.fromEntries(fields
    .filter(field => !fieldLabels[field]?.hidden && (!guided || editingField(field)))
    .map(field => [field, fieldValue(field)])
    .filter(([field, value]) => value !== originalValues?.[field]));
  function renderReviewExtras(result) {
    const profit = result.profit ?? { before: null, after: null };
    if (!profit || typeof profit !== "object" || !validProfit(profit.before ?? null) || !validProfit(profit.after ?? null)) return null;
    const unsafe = result.unsafe_ask ?? null;
    if (unsafe !== null && !shortText(unsafe)) return null;
    if ((result.requires_acknowledgement === true) !== (unsafe !== null)) return null;
    $("#edit-profit").textContent = (profit.before ?? null) === (profit.after ?? null)
      ? `Profit: ${profitText(profit.after ?? null)}` : `Profit: ${profitText(profit.before ?? null)} → ${profitText(profit.after ?? null)}`;
    $("#edit-unsafe-reason").textContent = unsafe || "";
    $("#edit-unsafe-ack").checked = false;
    $("#edit-unsafe").hidden = unsafe === null;
    $("#edit-confirm").disabled = unsafe !== null;
    return { requiresAck: unsafe !== null };
  }
  function showUndo() {
    $("#edit-undo").hidden = !persisted?.lastRequestId;
    $("#undo-start").disabled = Boolean(persisted?.pendingUndo);
    $("#undo-check").hidden = !persisted?.pendingUndo;
    syncPanel();
  }
  function enableQuickEdits() {
    if (!dialog || !configReady) return;
    const container = $("#unit-content");
    for (const row of container.querySelectorAll("[data-detail-field]")) {
      const field = row.dataset.detailField;
      if (!fields.includes(field) || row.querySelector("button") ||
          (SALE_FIELDS.includes(field) && (container.dataset.unitStatus !== SOLD || field === "order_number"))) continue;
      const button = document.createElement("button"), value = row.querySelector("p");
      button.type = "button"; button.className = "answer-edit";
      const label = row.querySelector("strong").textContent;
      button.setAttribute("aria-label", `Edit ${label}`);
      button.setAttribute("aria-description", value.textContent);
      const arrow = document.createElement("span");
      arrow.textContent = "›"; arrow.setAttribute("aria-hidden", "true");
      button.append(value.textContent, arrow);
      button.addEventListener("click", () => { void startEdit(field); });
      value.hidden = true; row.append(button); row.classList.add("editable-unit-value");
    }
  }
  function refreshSavedUnit() {
    if (dialog) document.dispatchEvent(new document.defaultView.Event("inventory-detail-changed"));
  }
  async function loadConfig() {
    const current = ++generation;
    if (!validId(inventoryId)) return;
    try {
      const config = await request("/api/inventory-edits/config");
      if (current !== generation) return;
      if (config.enabled !== true || ! ["isolated_test", "business_rehearsal", "business"].includes(config.scope) || typeof config.csrf_token !== "string"
          || !Array.isArray(config.fields) || !config.fields.length
          || !config.fields.every(field => typeof field === "string" && Object.hasOwn(FIELD_LABELS, field))) {
        root.hidden = true; return;
      }
      if (config.statuses !== undefined && (!Array.isArray(config.statuses) || config.statuses.length > 20
          || !config.statuses.every(value => typeof value === "string" && value.length > 0 && value.length <= 40))) { root.hidden = true; return; }
      fields = [...new Set(config.fields)]; statuses = config.statuses ? [...new Set(config.statuses)] : [];
      scope = config.scope; csrfToken = config.csrf_token; configReady = true;
      $("#edit-start").hidden = false;
      enableQuickEdits();
      try { persisted = JSON.parse(sessionStorage.getItem(storageKey) || "null"); } catch { persisted = null; }
      if (persisted && persisted.inventoryId === inventoryId && persisted.scope === scope) {
        if (persisted.pendingSave?.requestId && persisted.pendingSave?.reviewToken && persisted.pendingSave?.changes) {
          $("#edit-recovery").hidden = false;
          $("#edit-start").disabled = true;
          $("#edit-check").hidden = false;
          status("Last save didn't confirm.");
        }
        if (persisted.pendingUndo?.undoRequestId) {
          $("#undo-check").hidden = false;
          status("Last undo didn't confirm.");
        }
        showUndo();
      } else persisted = { inventoryId, scope: scope };
      if (!persisted?.pendingSave && !persisted?.pendingUndo) status("");
    } catch {
      if (current === generation) { root.hidden = true; }
    }
  }
  async function startEdit(field = "") {
    if (!configReady || saveBusy || persisted?.pendingSave || (field && !fields.includes(field))) return;
    directField = field;
    if (dialog && field) {
      $("#quick-edit-product").textContent = $("#unit-title").textContent;
      dialog.append(root);
      if (!dialog.open) dialog.showModal();
      form.querySelector('button[type="submit"]').textContent = "Review change";
    } else if (guided) form.querySelector('button[type="submit"]').textContent = "Review changes";
    const current = ++generation; clearReview(); $("#edit-form").hidden = true;
    status("Loading…");
    try {
      const result = await request(`/api/stock/${encodeURIComponent(inventoryId)}`);
      if (current !== generation) return;
      if (result.read_only !== true || !result.unit || result.unit.inventory_id !== inventoryId) throw new Error("Could not load the saved unit.");
      originalValues = mapValues(result.unit, fields);
      if (!originalValues) throw new Error("Some values couldn't be loaded.");
      for (const field of DATE_FIELDS) if (fields.includes(field)) originalValues[field] = storedDateToISO(originalValues[field]);
      renderFields(result.unit); $("#edit-form").hidden = false;
      status("");
      if (guided && field) {
        selected.add(field);
        guided.goTo(`[data-field="${field}"]`);
        fieldLabels[field]?.querySelector("input[type=text]")?.select();
      } else guided?.goTo();
    } catch (error) { if (current === generation) status(error.message, true); }
  }
  async function reviewEdit(event) {
    event?.preventDefault(); if (!configReady || saveBusy || reviewBusy) return;
    const changes = formChanges();
    if (!Object.keys(changes).length) { status("No changes."); return; }
    const current = ++generation; reviewBusy = true; $("#edit-review").hidden = true;
    guided?.refresh();
    try {
      const result = await request("/api/inventory-edits/review", { scope: scope, inventory_id: inventoryId, changes });
      if (current !== generation) return;
      if (result.scope !== scope || result.inventory_id !== inventoryId || typeof result.review_token !== "string"
          || !result.before || !result.after || !Number.isFinite(result.expires_in_seconds)) throw new Error("Invalid edit review. Retry from the latest unit.");
      if (!renderWarnings(result.warnings ?? [])) throw new Error("Invalid review warnings. No edit was saved.");
      const before = mapValues(result.before, fields), after = mapValues(result.after, fields);
      if (!before || !after) throw new Error("The edit review is incomplete. Retry from the latest unit.");
      const extras = renderReviewExtras(result);
      if (!extras) throw new Error("Invalid profit or ask review. No edit was saved.");
      reviewed = { changes, reviewToken: result.review_token, before, after, requiresAck: extras.requiresAck,
        expiresAt: Date.now() + result.expires_in_seconds * 1000 };
      showDifferences($("#edit-differences"), before, after); $("#edit-review").hidden = false;
      if (dialog) $("#edit-confirm").textContent = directField ? "Save change" : "Save";
      if (guided) { form.hidden = true; $("#edit-confirm").focus(); }
      status("");
    } catch (error) { if (current === generation) status(error.message, true); }
    finally { reviewBusy = false; guided?.refresh(); }
  }
  async function checkSavedEdit() {
    if (saveBusy || !persisted?.pendingSave?.requestId) return;
    if (!/^[0-9a-f]{32}$/i.test(persisted.pendingSave.requestId)) { status("Saved request is invalid. Refresh the page.", true); return; }
    saveBusy = true; $("#edit-check").disabled = true;
    status("Checking…");
    try {
      const result = await lookupRequest(persisted.pendingSave.requestId);
      if (!result) {
        $("#edit-fresh-review").hidden = false;
        status("It didn't save. Review again to retry.");
        return;
      }
      if (result.operation !== "edit" || result.request_id !== persisted.pendingSave.requestId || result.inventory_id !== inventoryId
          || !result.changes || !result.before || !result.after || typeof result.mirror_state !== "string") throw new Error("Saved request details could not be verified.");
      persisted = { inventoryId, scope: scope, lastRequestId: result.request_id }; persist();
      $("#edit-recovery").hidden = true; $("#edit-start").disabled = false; showUndo();
      status(result.mirror_state === "pending" ? "Saved. Sheet update pending." : "Saved.");
      refreshSavedUnit();
    } catch (error) { status(error.message, true); }
    finally { saveBusy = false; $("#edit-check").disabled = false; }
  }
  async function reviewSameSave() {
    if (reviewBusy || saveBusy || !persisted?.pendingSave) return;
    const pending = persisted.pendingSave, current = ++generation;
    reviewBusy = true; $("#edit-fresh-review").disabled = true; $("#edit-review").hidden = true;
    status("Loading…");
    try {
      const result = await request("/api/inventory-edits/review", { scope: scope, inventory_id: inventoryId, changes: pending.changes });
      if (current !== generation) return;
      if (result.scope !== scope || result.inventory_id !== inventoryId || typeof result.review_token !== "string"
          || !result.before || !result.after || !Number.isFinite(result.expires_in_seconds)) throw new Error("Invalid edit review. Retry from the latest unit.");
      if (!renderWarnings(result.warnings ?? [])) throw new Error("Invalid review warnings. No edit was saved.");
      const before = mapValues(result.before, fields), after = mapValues(result.after, fields);
      if (!before || !after) throw new Error("The edit review is incomplete. Retry from the latest unit.");
      const extras = renderReviewExtras(result);
      if (!extras) throw new Error("Invalid profit or ask review. No edit was saved.");
      persisted.pendingSave.reviewToken = result.review_token; persist();
      reviewed = { requestId: pending.requestId, changes: pending.changes, reviewToken: result.review_token, before, after,
        requiresAck: extras.requiresAck, expiresAt: Date.now() + result.expires_in_seconds * 1000 };
      showDifferences($("#edit-differences"), before, after); $("#edit-review").hidden = false;
      $("#edit-fresh-review").hidden = true;
      status("");
    } catch (error) { if (current === generation) status(error.message, true); }
    finally { reviewBusy = false; $("#edit-fresh-review").disabled = false; }
  }
  async function confirmSave() {
    if (saveBusy) return;
    const item = reviewed;
    if (!item || item.expiresAt <= Date.now()) {
      clearReview();
      if (guided && !persisted?.pendingSave) {
        form.hidden = false;
        guided.goTo(directField ? `[data-field="${directField}"]` : "#edit-question-summary");
      }
      status("Review expired. Review again.", true);
      return;
    }
    if (item.requiresAck && $("#edit-unsafe-ack").checked !== true) { status("Tick Save anyway, or go back.", true); return; }
    const id = item.requestId || uuid();
    if (!/^[0-9a-f]{32}$/i.test(id)) { status("Couldn't start the save. Review again.", true); return; }
    const pendingSave = { requestId: id, reviewToken: item.reviewToken, changes: item.changes };
    persisted = { ...(persisted || {}), inventoryId, scope: scope, pendingSave };
    if (!persist()) return;
    saveBusy = true;
    $("#edit-start").disabled = true;
    $("#edit-confirm").disabled = true; $("#edit-form").hidden = true;
    status("Saving…");
    try {
      const body = { scope: scope, inventory_id: inventoryId, changes: item.changes, request_id: id, review_token: item.reviewToken };
      if (item.requiresAck) body.acknowledge_unsafe_ask = true;
      const result = await request("/api/inventory-edits/confirm", body);
      if (result.inventory_id !== inventoryId || result.request_id !== id || !result.changes
          || !result.before || !result.after || typeof result.mirror_state !== "string") throw new Error("The save reply could not be verified. Retry the same request.");
      persisted = { inventoryId, scope: scope, lastRequestId: id };
      persist(); clearReview(); $("#edit-recovery").hidden = true; $("#edit-start").disabled = false; showUndo();
      status(result.mirror_state === "pending" ? "Edit saved. Sheet update pending." : "Edit saved.");
      if (dialog?.open) dialog.close();
      refreshSavedUnit();
    } catch (error) {
      reviewed = null; $("#edit-review").hidden = true;
      $("#edit-recovery").hidden = false;
      $("#edit-start").disabled = true;
      $("#edit-check").hidden = false;
      $("#edit-fresh-review").hidden = error.status !== 404 && error.status !== 409;
      status(`${error.message} Check if it saved.`, true);
    } finally { saveBusy = false; $("#edit-confirm").disabled = Boolean(reviewed?.requiresAck && $("#edit-unsafe-ack").checked !== true); }
  }
  async function startUndo() {
    if (undoBusy || !persisted?.lastRequestId) return;
    const current = ++generation; undoReviewed = null; $("#undo-review").hidden = true;
    try {
      const result = await request("/api/inventory-edits/undo/review", { scope: scope, request_id: persisted.lastRequestId });
      if (current !== generation) return;
      if (result.scope !== scope || result.inventory_id !== inventoryId || typeof result.review_token !== "string"
          || !result.before || !result.after || !Number.isFinite(result.expires_in_seconds)) throw new Error("Invalid undo review. Refresh the saved unit and try again.");
      const before = mapValues(result.before, fields), after = mapValues(result.after, fields);
      if (!before || !after) throw new Error("The undo review is incomplete.");
      undoReviewed = { reviewToken: result.review_token, before, after, expiresAt: Date.now() + result.expires_in_seconds * 1000 };
      if (persisted.pendingUndo) {
        persisted.pendingUndo.reviewToken = result.review_token;
        persisted.pendingUndo.before = before; persisted.pendingUndo.after = after; persist();
      }
      $("#undo-start").textContent = "Undo last edit";
      showDifferences($("#undo-differences"), before, after); $("#undo-review").hidden = false;
      status("");
    } catch (error) { if (current === generation) status(error.message, true); }
  }
  function invalidateEditReview() {
    if (saveBusy) return;
    if (reviewed || reviewBusy) {
      generation++; clearReview();
      status("Values changed. Review again.");
    }
  }
  async function confirmUndo() {
    if (undoBusy) return;
    if (!undoReviewed || undoReviewed.expiresAt <= Date.now()) { status("Review expired. Try undo again.", true); return; }
    const pending = persisted?.pendingUndo;
    const undoRequestId = pending?.undoRequestId || uuid(), originalRequestId = pending?.originalRequestId || persisted.lastRequestId;
    persisted.pendingUndo = { undoRequestId, originalRequestId, reviewToken: undoReviewed.reviewToken,
      before: undoReviewed.before, after: undoReviewed.after };
    if (!persist()) return;
    undoBusy = true;
    $("#undo-start").disabled = true;
    $("#undo-confirm").disabled = true;
    try {
      const result = await request("/api/inventory-edits/undo/confirm", { scope: scope, request_id: originalRequestId,
        undo_request_id: undoRequestId, review_token: persisted.pendingUndo.reviewToken });
      if (result.inventory_id !== inventoryId || result.original_request_id !== originalRequestId || !result.before || !result.after) throw new Error("Undo reply could not be verified.");
      persisted = { inventoryId, scope: scope }; persist();
      undoReviewed = null; $("#undo-review").hidden = true; showUndo();
      status(result.mirror_state === "pending" ? "Undo saved. Sheet update pending." : "Undo saved.");
      refreshSavedUnit();
    } catch (error) { undoReviewed = null; $("#undo-review").hidden = true; $("#undo-check").hidden = false; $("#undo-start").disabled = false; $("#undo-start").textContent = "Undo last edit"; status(`${error.message} Check if undo saved.`, true); }
    finally { undoBusy = false; $("#undo-confirm").disabled = false; }
  }
  async function checkSavedUndo() {
    if (undoBusy || !persisted?.pendingUndo?.undoRequestId) return;
    if (!/^[0-9a-f]{32}$/i.test(persisted.pendingUndo.undoRequestId)) { status("Saved undo is invalid. Refresh the page.", true); return; }
    undoBusy = true; $("#undo-check").disabled = true;
    try {
      const pending = persisted.pendingUndo, result = await lookupRequest(pending.undoRequestId);
      if (!result) {
        $("#undo-start").disabled = false; $("#undo-start").textContent = "Undo last edit";
        status("Undo didn't save. Try again."); return;
      }
      if (result.operation !== "undo" || result.request_id !== pending.undoRequestId || result.original_request_id !== pending.originalRequestId
          || result.inventory_id !== inventoryId || !result.before || !result.after) throw new Error("Saved undo details could not be verified.");
      persisted = { inventoryId, scope: scope }; persist(); showUndo();
      status(result.mirror_state === "pending" ? "Undo saved. Sheet update pending." : "Undo saved.");
      refreshSavedUnit();
    } catch (error) { status(error.message, true); }
    finally { undoBusy = false; $("#undo-check").disabled = false; }
  }
  $("#edit-start").addEventListener("click", () => { void startEdit(); });
  $("#edit-form").addEventListener("submit", event => { void reviewEdit(event); });
  const fieldsChanged = () => { syncSaleFields(); invalidateEditReview(); guided?.refresh(); };
  $("#edit-fields").addEventListener("input", fieldsChanged);
  $("#edit-fields").addEventListener("change", fieldsChanged);
  $("#edit-unsafe-ack").addEventListener("change", () => {
    if (!saveBusy) $("#edit-confirm").disabled = Boolean(reviewed?.requiresAck && $("#edit-unsafe-ack").checked !== true);
  });
  function cancelEdit() {
    if (saveBusy) { status("Saving… please wait."); return; }
    generation++; $("#edit-form").hidden = true; clearReview(); status("");
    if (dialog?.open) dialog.close();
  }
  $("#edit-cancel").addEventListener("click", cancelEdit);
  $("#edit-review-cancel").addEventListener("click", () => {
    if (saveBusy) { status("Saving… please wait."); return; }
    generation++; clearReview(); status("");
    if (guided && !persisted?.pendingSave) {
      form.hidden = false; syncPanel();
      guided.goTo(directField ? `[data-field="${directField}"]` : "#edit-question-summary");
    }
  });
  $("#edit-confirm").addEventListener("click", () => { void confirmSave(); });
  $("#edit-check").addEventListener("click", () => { void checkSavedEdit(); });
  $("#edit-fresh-review").addEventListener("click", () => { void reviewSameSave(); });
  $("#undo-start").addEventListener("click", () => { void startUndo(); });
  $("#undo-confirm").addEventListener("click", () => { void confirmUndo(); });
  $("#undo-check").addEventListener("click", () => { void checkSavedUndo(); });
  $("#undo-cancel").addEventListener("click", () => {
    if (undoBusy) { status("Undoing… please wait."); return; }
    generation++; undoReviewed = null; $("#undo-review").hidden = true; status("");
  });
  if (dialog) {
    document.addEventListener("inventory-detail-rendered", enableQuickEdits);
    $("#quick-edit-close").addEventListener("click", cancelEdit);
    dialog.addEventListener("cancel", event => { event.preventDefault(); cancelEdit(); });
    dialog.addEventListener("close", () => {
      dialog.before(root);
      directField = "";
    });
  }
  void loadConfig().then(() => {
    if (new URLSearchParams(location?.search).get("edit") === "1") return startEdit();
  });
  return { loadConfig, startEdit, reviewEdit, confirmSave, startUndo, confirmUndo };
}

if (typeof document !== "undefined" && document.querySelector("#inventory-edit")) bootInventoryEdit({ document, fetch });
