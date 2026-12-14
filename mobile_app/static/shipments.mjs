import { guideForm, showAnswers } from "./guided-form.mjs";
import { productLabel } from "./product-picker.mjs";

const $ = id => document.getElementById(id);
const ID = /^[0-9a-f]{32}$/;
const INVENTORY_ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const KEY = "inventoryiq-shipment-request";
const DETAILS = {state: "Status", carrier: "Carrier", tracking: "Tracking", service: "Service"};
const STATES = {ready: "Ready", labelled: "Labelled", handed_to_carrier: "Shipped",
  delivered: "Delivered", failed: "Failed", needs_review: "Needs review"};
const PROGRESS = ["ready", "labelled", "handed_to_carrier"];
const saleId = new URLSearchParams(location.search).get("sale");
const form = $("shipment-create"), dialog = $("shipment-edit");
let scope, csrf, context, createReview, editReview, editTarget, directField, reviewVersion = 0;
let pending = readPending(), busy = false, searchGeneration = 0, nextOffset, timer;

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
    headers: { "X-Scan-Request": "1", ...(body ? { "Content-Type": "application/json", "X-CSRF-Token": csrf } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data || typeof data !== "object") {
    const error = new Error(data?.error || "Shipment request unavailable.");
    error.status = response.status; throw error;
  }
  return data;
}

function showStatus(id, text) {
  const node = $(id); node.textContent = text;
  if (id !== "status") node.hidden = !text;
}

function readPending() {
  try {
    const item = JSON.parse(sessionStorage.getItem(KEY) || "null");
    return ID.test(item?.id || "") && typeof item.update === "boolean" ? item : null;
  } catch { return null; }
}

function valueOf(name) { return form.elements.namedItem(name).value.trim() || null; }

function createDetails() {
  return {inventory_id: context.product.inventory_id, sale_id: context.sale_id, carton_id: context.carton.carton_id,
    ...Object.fromEntries(Object.keys(DETAILS).map(field => [field, valueOf(field)]))};
}

function fieldValue(field, value) { return field === "state" ? STATES[value] || "Choose a status" : value || "Not entered"; }

function validDetail(field, value) {
  if (!value || field === "state") return "";
  if (field === "tracking") return /^[A-Za-z0-9-]{4,80}$/.test(value) ? "" : "Enter a tracking number using letters, numbers or dashes.";
  return /^[A-Za-z0-9][A-Za-z0-9 .&/()-]{0,59}$/.test(value) ? "" : "Enter a " + DETAILS[field].toLowerCase() + " name.";
}

function showCreateSummary() {
  directField = null;
  showAnswers($("shipment-create-answers"), Object.entries(DETAILS).map(([key, label]) =>
    [label, fieldValue(key, valueOf(key)), key]), field => {
    if (busy || pending) return;
    invalidateCreateReview();
    directField = field;
    guide.goTo("#shipment-" + field + "-step");
  });
  void prepareCreateReview();
}

const guide = guideForm(form, {
  enterSubmits: true,
  available: step => {
    const optional = ["carrier", "tracking", "service"].find(field => step.id === `shipment-${field}-step`);
    return !optional || directField === optional || (optional !== "service" && valueOf("state") !== "ready");
  },
  paused: () => busy || Boolean(pending),
  validate: input => validDetail(input.name, input.value.trim()),
  backStep: step => directField && step.id !== "shipment-create-summary" ? $("shipment-create-summary") : undefined,
  nextStep: () => directField ? $("shipment-create-summary") : undefined,
  onStep: step => {
    if (step.id === "shipment-create-summary" && context?.carton) showCreateSummary();
    else $("shipment-review-again").hidden = true;
  },
});

function invalidateCreateReview() {
  ++reviewVersion;
  createReview = null; $("shipment-create-save").disabled = true; $("shipment-review-again").hidden = true;
  showStatus("shipment-context-status", "");
}

async function prepareCreateReview() {
  if (!context?.carton || context.blocked || busy || pending) return;
  invalidateCreateReview();
  const version = reviewVersion, shipment = createDetails();
  if (!shipment.state || ((shipment.state === "handed_to_carrier" || shipment.tracking) && !shipment.carrier)) {
    showStatus("shipment-context-status", !shipment.state ? "Choose a shipment status." : "Add the carrier before saving.");
    return;
  }
  for (const field of Object.keys(DETAILS)) {
    const issue = validDetail(field, shipment[field]);
    if (issue) { showStatus("shipment-context-status", issue); return; }
  }
  showStatus("shipment-context-status", "Checking shipment…");
  try {
    const data = await api("/api/shipments/review", {scope, shipment});
    if (version !== reviewVersion) return;
    if (data.scope !== scope || typeof data.review_token !== "string" || data.shipment?.ready_for_recording !== true ||
        Object.keys(shipment).some(key => data.shipment[key] !== shipment[key])) {
      throw new Error("Couldn’t verify that shipment review.");
    }
    createReview = {shipment, token: data.review_token};
    $("shipment-create-save").disabled = false;
    showStatus("shipment-context-status", "");
  } catch (error) {
    if (version !== reviewVersion) return;
    showStatus("shipment-context-status", error.message);
    $("shipment-review-again").hidden = false;
  }
}

function usableLinks(shipment) {
  return INVENTORY_ID.test(shipment?.inventory_id || "") && ID.test(shipment.sale_id || "") && ID.test(shipment.carton_id || "");
}

function renderShipment(shipment) {
  const row = document.createElement("li"), info = document.createElement("div");
  info.style.width = "100%";
  const name = document.createElement("strong"), meta = document.createElement("p");
  const reference = document.createElement("small");
  const saleShipment = shipment.sale_shipment;
  const product = shipment.items[0];
  name.textContent = saleShipment && product ? productLabel(product) : shipment.carton_name || "Unnamed carton";
  const date = Date.parse(shipment.date);
  meta.textContent = [saleShipment && shipment.carton_name, !saleShipment && STATES[shipment.state],
    Number.isFinite(date) && new Date(date).toLocaleDateString()].filter(Boolean).join(" · ");
  reference.textContent = "Shipment ID " + shipment.shipment_id;
  reference.className = "shipment-reference";
  info.append(name, meta, reference);
  if (saleShipment) {
    const fields = document.createElement("dl");
    fields.className = "question-summary editable-answers";
    const editable = usableLinks(saleShipment) && ID.test(shipment.shipment_id || "") && PROGRESS.includes(saleShipment.state);
    showAnswers(fields, Object.entries(DETAILS).map(([key, label]) =>
      [label, fieldValue(key, saleShipment[key]), editable ? key : null]), field => startEdit(shipment, field, name.textContent));
    info.append(fields);
  } else {
    const contents = document.createElement("ul");
    contents.className = "shipment-contents";
    for (const item of shipment.items) {
      const line = document.createElement("li");
      line.textContent = [item.product_name, item.style_code, item.size && "Size " + item.size,
        item.inventory_id].filter(Boolean).join(" · ");
      contents.append(line);
    }
    info.append(contents);
  }
  row.append(info); return row;
}

async function searchShipments(append = false) {
  const generation = ++searchGeneration;
  $("shipment-more").hidden = true;
  const params = new URLSearchParams({query: $("shipment-query").value.trim(), offset: append ? nextOffset : 0});
  const list = $("shipment-list");
  if (!append) list.replaceChildren();
  showStatus("status", "Loading…");
  try {
    const data = await api("/api/shipments?" + params);
    if (generation !== searchGeneration) return;
    for (const shipment of data.shipments) list.append(renderShipment(shipment));
    nextOffset = data.next_offset;
    $("shipment-more").hidden = nextOffset === null;
    showStatus("status", list.children.length ? "" : params.get("query") ? "No matching shipments." : "No shipments yet.");
  } catch (error) {
    if (generation === searchGeneration) showStatus("status", error.message);
  }
}

async function loadSale() {
  if (saleId === null) return;
  context = null;
  $("shipment-search-section").hidden = true;
  $("sale-shipment").hidden = false;
  form.hidden = true; $("shipment-open-cartons").hidden = true;
  showStatus("shipment-context-status", "Finding the linked sale and carton…");
  try {
    if (!ID.test(saleId)) throw new Error("Open Ship sale from a saved sale.");
    const data = await api("/api/shipments/sales/" + saleId);
    if (data.scope !== scope || data.sale_id !== saleId || !INVENTORY_ID.test(data.product?.inventory_id || "")) {
      throw new Error("Couldn’t verify the linked sale.");
    }
    context = data;
    $("shipment-back-sale").href = "/direct-sales?sale=" + saleId;
    $("shipment-product").textContent = productLabel(data.product);
    $("shipment-carton").hidden = !data.carton;
    $("shipment-carton").textContent = data.carton?.label ? "Carton: " + data.carton.label : "";
    if (ID.test(data.shipment_id || "")) {
      $("shipment-search-section").hidden = false;
      $("shipment-search").hidden = true;
      $("shipment-query").value = data.shipment_id;
      showStatus("shipment-context-status", "Shipment already recorded. You can update its details below.");
    } else if (data.blocked) {
      showStatus("shipment-context-status", data.blocked);
      $("shipment-open-cartons").hidden = !data.blocked.toLowerCase().includes("carton");
    } else if (!ID.test(data.carton?.carton_id || "")) throw new Error("Couldn’t verify the linked carton.");
    else {
      showStatus("shipment-context-status", "");
      form.hidden = false;
    }
  } catch (error) { showStatus("shipment-context-status", error.message); }
}

function startEdit(row, field, product) {
  if (busy || pending) { $("shipment-recovery").scrollIntoView({block: "nearest"}); return; }
  const shipment = row.sale_shipment;
  const state = field === "state", input = $("shipment-edit-input");
  editTarget = {id: row.shipment_id, shipment, field}; editReview = null;
  $("shipment-edit-title").textContent = "Edit " + DETAILS[field].toLowerCase();
  $("shipment-edit-product").textContent = product;
  input.hidden = state; $("shipment-edit-input-label").hidden = state;
  $("shipment-edit-input-label").textContent = DETAILS[field];
  input.maxLength = field === "tracking" ? 80 : 60;
  input.value = state ? "" : shipment[field] || "";
  const selector = $("shipment-edit-state");
  selector.hidden = !state; $("shipment-edit-state-label").hidden = !state;
  if (state) selector.replaceChildren(...PROGRESS.slice(PROGRESS.indexOf(shipment.state)).map(value =>
    new Option(STATES[value], value)));
  $("shipment-edit-reviewed").hidden = true; $("shipment-edit-form").hidden = false;
  showStatus("shipment-edit-status", "");
  dialog.showModal();
  (state ? selector : input).focus();
  if (!state) input.select();
}

async function reviewEdit(event) {
  event.preventDefault();
  if (busy || pending || !editTarget) return;
  const {id, shipment, field} = editTarget;
  const value = (field === "state" ? $("shipment-edit-state") : $("shipment-edit-input")).value.trim() || null;
  const issue = validDetail(field, value);
  if ((field === "state" && value === "handed_to_carrier" && !shipment.carrier) ||
      (field === "tracking" && value && !shipment.carrier)) {
    showStatus("shipment-edit-status", "Add a carrier on this shipment first."); return;
  }
  if (issue || value === shipment[field]) {
    showStatus("shipment-edit-status", issue || "Enter a change to review."); return;
  }
  busy = true; $("shipment-edit-review").disabled = true;
  showStatus("shipment-edit-status", "Checking change…");
  try {
    const proposed = {...shipment, [field]: value};
    const data = await api("/api/shipments/" + id + "/update/review", {
      scope, shipment: proposed, field, expected_value: shipment[field],
    });
    if (data.scope !== scope || data.shipment_id !== id || typeof data.review_token !== "string" ||
        Object.keys(proposed).some(key => data.new?.[key] !== proposed[key]) ||
        Object.keys(DETAILS).some(key => data.old?.[key] !== shipment[key])) {
      throw new Error("Couldn’t verify this change. Refresh before reviewing.");
    }
    editReview = {shipment: proposed, token: data.review_token, shipmentId: id};
    showAnswers($("shipment-edit-answers"), [["Before", fieldValue(field, shipment[field])], ["After", fieldValue(field, value)]]);
    $("shipment-edit-form").hidden = true; $("shipment-edit-reviewed").hidden = false;
    showStatus("shipment-edit-status", "");
    $("shipment-edit-save").focus();
  } catch (error) { showStatus("shipment-edit-status", error.message); }
  finally { busy = false; $("shipment-edit-review").disabled = false; }
}

function recoveryReady(text, retry = false) {
  $("shipment-recovery").hidden = !pending;
  $("shipment-recovery-result").textContent = text;
  $("shipment-retry").hidden = !retry;
  if (pending) $("shipment-create-save").disabled = true;
  guide.refresh();
}

function canRetry(item) {
  return item.body?.scope === scope && item.body.request_id === item.id && typeof item.body.review_token === "string" &&
    usableLinks(item.body.shipment) && (!item.update || ID.test(item.shipmentId || ""));
}

async function savedShipment(result) {
  const expected = pending.body?.shipment;
  const saved = pending.update ? result.new : result;
  if (result.scope !== scope || !ID.test(result.shipment_id || "") || (pending.update && pending.shipmentId &&
      result.shipment_id !== pending.shipmentId) || (expected && !["sale_id", "inventory_id", "carton_id"].every(
        key => expected[key] === saved?.[key]))) throw new Error("Couldn’t verify the saved shipment.");
  sessionStorage.removeItem(KEY); pending = null; createReview = null; editReview = null;
  if (dialog.open) dialog.close();
  recoveryReady("");
  if (saleId !== null) {
    await loadSale();
    if (context?.shipment_id) await searchShipments();
    if (saleId !== saved?.sale_id) showStatus("status", "The previous shipment request was saved.");
  } else {
    $("shipment-query").value = result.shipment_id;
    await searchShipments();
    showStatus("status", "Shipment saved.");
  }
}

async function checkPending(rejection = "") {
  if (!pending) return;
  recoveryReady("Checking the saved request…");
  try {
    const path = pending.update ? "/api/shipments/update/requests/" : "/api/shipments/requests/";
    await savedShipment(await api(path + pending.id));
  } catch (error) {
    if (error.status !== 404) { recoveryReady("Couldn’t verify the last shipment request. Check again."); return; }
    if (rejection || !canRetry(pending)) {
      sessionStorage.removeItem(KEY); pending = null;
      recoveryReady("");
      if (saleId !== null) { await loadSale(); showStatus("shipment-context-status", rejection || "Review this shipment again."); }
      else showStatus("status", rejection || "Review this shipment again.");
    } else recoveryReady("No saved result yet. You can retry the same reviewed request.", true);
  }
}

async function confirmRequest(review, retry = false) {
  if (busy || (retry ? !pending || !canRetry(pending) : pending || !review)) return;
  if (!retry) {
    const id = crypto.randomUUID().replaceAll("-", "");
    const shipmentId = review.shipmentId || null;
    const item = {id, update: shipmentId !== null, shipmentId,
      body: {scope, shipment: review.shipment, request_id: id, review_token: review.token}};
    try { sessionStorage.setItem(KEY, JSON.stringify(item)); }
    catch { showStatus(dialog.open ? "shipment-edit-status" : "shipment-context-status", "Browser storage is needed to recover this shipment."); return; }
    pending = item;
  }
  busy = true;
  dialog.close();
  recoveryReady("Saving shipment…");
  try {
    const path = pending.update ? "/api/shipments/" + pending.shipmentId + "/update/confirm" : "/api/shipments/confirm";
    await savedShipment(await api(path, pending.body));
  } catch (error) {
    await checkPending([400, 409].includes(error.status) ? error.message : "");
  } finally { busy = false; guide.refresh(); }
}

$("shipment-search").addEventListener("submit", event => {
  event.preventDefault(); clearTimeout(timer); void searchShipments();
});
$("shipment-query").addEventListener("input", () => {
  ++searchGeneration; clearTimeout(timer); $("shipment-more").hidden = true;
  timer = setTimeout(() => void searchShipments(), 200);
});
$("shipment-more").addEventListener("click", () => void searchShipments(true));
form.addEventListener("input", () => {
  invalidateCreateReview();
  const carrier = form.elements.namedItem("carrier");
  carrier.required = valueOf("state") === "handed_to_carrier" || Boolean(valueOf("tracking"));
  $("shipment-carrier-step").toggleAttribute("data-optional", !carrier.required);
  guide.refresh();
});
form.addEventListener("submit", event => { event.preventDefault(); void confirmRequest(createReview); });
$("shipment-review-again").addEventListener("click", () => void prepareCreateReview());
$("shipment-edit-form").addEventListener("submit", event => void reviewEdit(event));
$("shipment-edit-close").addEventListener("click", () => { if (!busy) dialog.close(); });
dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
$("shipment-edit-back").addEventListener("click", () => {
  editReview = null; $("shipment-edit-reviewed").hidden = true; $("shipment-edit-form").hidden = false;
  $(editTarget.field === "state" ? "shipment-edit-state" : "shipment-edit-input").focus();
});
$("shipment-edit-save").addEventListener("click", () => void confirmRequest(editReview));
$("shipment-check").addEventListener("click", async () => {
  if (busy || !pending) return;
  busy = true;
  try { await checkPending(); } finally { busy = false; guide.refresh(); }
});
$("shipment-retry").addEventListener("click", () => void confirmRequest(null, true));

try {
  const config = await api("/api/shipments/config");
  if (!config.enabled) showStatus("status", "Shipments are unavailable.");
  else {
    if (!["isolated_test", "business_rehearsal", "business"].includes(config.scope) || typeof config.csrf_token !== "string") {
      throw new Error("Invalid shipment configuration.");
    }
    scope = config.scope; csrf = config.csrf_token;
    $("shipment-search-section").hidden = saleId !== null;
    $("shipment-query").value = (new URLSearchParams(location.search).get("query") || "").slice(0, 200);
    await loadSale();
    if (saleId === null || context?.shipment_id) await searchShipments();
    else showStatus("status", "");
    if (pending) {
      busy = true;
      try { await checkPending(); } finally { busy = false; guide.refresh(); }
    }
  }
} catch (error) { showStatus("status", error.message); }
