import { animateBatchStep, applyCatalog, catalogDetails, COSTS, DETAILS, discardBatchDraft, LIMIT, loadDraft, navigateBatch, rowCount, rowName,
  purchaseSourceCode, purchaseSourceLabel, saveDraft, SAVED_BATCH, SAVED_STYLE_PURCHASE } from "./batch-intake.mjs";
import { readInventoryResponse } from "./inventory-response.mjs";
import { ProductLookups } from "./product-lookup.mjs";
import { calculatedCost, suggestedTax } from "./purchase-tax.mjs";
import { SellerMarkets } from "./seller-market.mjs";
import { guideForm, missingAnswer, positivePrice, showAnswers } from "./guided-form.mjs";

const $ = selector => document.querySelector(selector);
const stylePurchase = new URLSearchParams(window.location.search).get("style_purchase") === "1";
const returnPage = stylePurchase ? "/inventory" : "/";
const draft = loadDraft(window, stylePurchase);
const section = $("#batch-style"), form = $("#batch-style-form"), sizes = $("#batch-review-sizes");
const pageStatus = $("#batch-review-status"), status = $("#batch-save-status");
const next = $("#batch-next-style"), previous = $("#batch-previous-style");
const keys = ["date", "store", "price"];
const field = key => form.elements.namedItem(key);
const storeChoice = field("store_choice"), customStore = $("#batch-custom-store");
const MANUAL_STORE = "__custom__";
let storeOptions = [];
const editorHost = $("#batch-pair-editor-host");
let current, editedId, busy = false, reviewed, photoRow;
let removeMode = false, activeCatalog, sizeMessage = "";
let stepMotion, directEdit = false;
const photos = new SellerMarkets(() => drawPhoto());
const sizeCatalog = new Map();
const sizeGrid = $("#batch-size-grid"), adjustments = $("#batch-adjustments");
const sizeKey = value => value.trim().toUpperCase();
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const collator = new Intl.Collator("en-CA", { numeric: true });
const guide = guideForm(form, {
  submit: next,
  paused: () => busy || Boolean(editedId) || Boolean(reviewed),
  nextStep(step) {
    if (step.id === "batch-store-choice" && storeChoice.value === MANUAL_STORE) return customStore;
    return directEdit ? $("#batch-style-summary") : undefined;
  },
  backStep(step) { return directEdit && step.id !== "batch-style-summary" ? $("#batch-style-summary") : undefined; },
  onStep(step) { if (step.id === "batch-style-summary") directEdit = false; },
  available(step) {
    if (!current) return false;
    if (draft.pending) return step.id === "batch-style-summary";
    if (step === customStore && storeChoice.value !== MANUAL_STORE) return false;
    return rowCount(current.rows) || !step.querySelector("input, select");
  },
  validate(input) {
    if (input.name === "store" && missingAnswer(input.value)) return "Enter the store for this style.";
    if (input.name === "price" && !positivePrice(input.value.trim())) return "Enter an amount above zero with up to two decimal places.";
  },
  validateStep(step) {
    if (stylePurchase && step.id === "batch-size-question" && !rowCount(current.rows)) return "Select at least one size.";
    if (step.id === "batch-size-question" && current.rows.some(row => row.quantity && !row.details)) {
      return "Enter the missing pair details before continuing.";
    }
    if (step.id === "batch-style-summary" && !draft.pending && styleTotal(current) === null) {
      return "Check the per-pair costs in Pair details.";
    }
  },
});

function groupKey(row) {
  return row.details ? `style:${row.details.style_code.trim().toUpperCase()}` : `row:${row.id}`;
}

function groups() {
  const mapped = new Map();
  for (const row of draft.rows) {
    const key = groupKey(row);
    if (!mapped.has(key)) mapped.set(key, { key, rows: [] });
    mapped.get(key).rows.push(row);
  }
  return [...mapped.values()];
}

function purchaseDetails(group) {
  if (draft.styleDetails[group.key]) return draft.styleDetails[group.key];
  const prior = draft.styleDetails[draft.checked.at(-1)];
  return { store: prior?.store || draft.store, date: prior?.date || draft.date, price: draft.price };
}

function cents(value) {
  if (typeof value !== "string" || !positivePrice(value)) return null;
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
}

function styleTotal(group) {
  if (!rowCount(group.rows)) return 0n;
  const { price } = purchaseDetails(group);
  if (cents(price) === null || group.rows.some(row => row.quantity && !row.details)) return null;
  let amount = 0n;
  for (const row of group.rows) {
    if (!row.quantity) continue;
    const value = cents(row.total_cost ||
      calculatedCost(row.price_paid || price, suggestedTax(row.details).rate)?.total || "");
    if (value === null) return null;
    amount += value * BigInt(row.quantity);
  }
  return amount;
}

function showTotal() {
  const last = groups().every(group => group.key === current.key || draft.checked.includes(group.key));
  const groupTotals = (last ? groups() : [current]).map(styleTotal);
  const amount = groupTotals.includes(null) ? null : groupTotals.reduce((sum, value) => sum + value, 0n);
  $("#batch-style-total").textContent = amount === null ? "" :
    `${stylePurchase ? "Purchase" : last ? "Batch" : "Style"} total · CAD $${amount / 100n}.${String(amount % 100n).padStart(2, "0")}`;
  next.textContent = draft.pending ? "Retry save" : stylePurchase ? "Save purchase" : last ? "Save batch" : "Next style";
  if (!draft.pending && !last && !rowCount(current.rows)) next.textContent = "Skip style";
  const { store, date, price } = purchaseDetails(current);
  showAnswers($("#batch-style-answers"), draft.pending ? [["Batch", `${rowCount(draft.pending.items)} pairs`]] : [
    ["Sizes", current.rows.filter(row => row.quantity).map(row => `${row.quantity} × ${row.details?.size || "Needs details"}`).join(" · ") || "No pairs", "sizes"],
    ...(rowCount(current.rows) ? [["Purchase date", date, "date"], ["Store", purchaseSourceLabel(store), "store"], ["Before tax / pair", `CAD $${price}`, "price"]] : []),
  ], key => {
    if (busy || draft.pending || reviewed || editedId) return;
    directEdit = true;
    const target = { sizes: "#batch-size-question", store: "#batch-store-choice" }[key];
    guide.goTo(target || `[data-question]:has([name="${key}"])`);
  });
  $("#batch-style-summary .question-title").textContent = draft.pending ? "Check the last save" :
    stylePurchase ? "Review your purchase" : last ? "Review and save batch" : "Review this style";
}

function persist() {
  if (saveDraft(window, draft, stylePurchase)) return true;
  pageStatus.textContent = "Device storage is unavailable. Keep this page open and retry.";
  return false;
}

function belongsToCatalog(row) {
  if (!row.catalog || !row.details) return false;
  const matched = catalogDetails(row.catalog);
  return DETAILS.every(key => row.details[key] === matched[key]);
}

function drawPhoto() {
  const node = $("#batch-style-photo");
  node.replaceChildren();
  if (!photoRow) return;
  const product = photoRow.catalog;
  if (!product.image_url) {
    photos.mountImage(node, photoRow.code, product);
    return;
  }
  const img = document.createElement("img");
  img.alt = product.title;
  img.referrerPolicy = "no-referrer";
  img.src = product.image_url;
  img.addEventListener("error", () => {
    if (node.contains(img)) {
      img.remove();
      loadMarketPhoto(photoRow);
    }
  });
  node.append(img);
}

function loadMarketPhoto(row) {
  if (!row) return;
  // The existing reader verifies the catalog product before exposing its photo.
  const marketRow = { ...row, catalog: { ...row.catalog, image_url: null } };
  photoRow = marketRow;
  photos.scopes.set(row.code.key, "product");
  void photos.lookup(row.code, row.catalog, "product");
  drawPhoto();
}

function action(symbol, label, handler, disabled = false) {
  const button = document.createElement("button");
  button.type = "button"; button.className = "secondary action-icon";
  button.textContent = symbol; button.title = label; button.setAttribute("aria-label", label);
  button.disabled = disabled; button.addEventListener("click", handler);
  return button;
}

function changeRows(key, focusSize) {
  reviewed = null;
  draft.checked = draft.checked.filter(checked => checked !== current.key && checked !== key);
  draft.reviewKey = key;
  persist(); render();
  if (focusSize) {
    [...sizeGrid.children].find(button => button.dataset.size === focusSize)?.focus({ preventScroll: true });
  }
}

function edit(row, newSize = false) {
  if (busy || draft.pending || editedId) return;
  editedId = row.id;
  const editor = $("#batch-editor").content.firstElementChild.cloneNode(true);
  const input = key => editor.elements.namedItem(key);
  for (const key of [...DETAILS, ...COSTS]) input(key).value = row.details?.[key] ?? row[key] ?? (key === "item_type" ? "Footwear" : "");
  editor.querySelector("[data-editor-note]").hidden = row.quantity === 1;
  editor.querySelector("[data-cancel]").addEventListener("click", () => {
    if (newSize) draft.rows = draft.rows.filter(value => value !== row);
    editedId = null; render(); guide.goTo("#batch-size-question");
  });
  editor.addEventListener("submit", event => {
    event.preventDefault();
    const details = Object.fromEntries(DETAILS.map(key => [key, input(key).value.trim()]));
    const costs = Object.fromEntries(COSTS.map(key => [key, input(key).value.trim()]));
    const changed = { ...row, details, ...costs };
    if (row.quantity > 1 && COSTS.some(key => costs[key] !== row[key])) {
      row.quantity--;
      draft.rows.splice(draft.rows.indexOf(row) + 1, 0, { ...changed, id: window.crypto.randomUUID(), quantity: 1 });
    } else Object.assign(row, changed);
    editedId = null;
    changeRows(groupKey(changed));
  });
  editorHost.replaceChildren(editor);
  controls();
  const editorGuide = guideForm(editor, {
    available: step => !newSize || !step.querySelector("input, select") ||
      Boolean(step.querySelector('[name="size"], [name="size_system"]')),
    validate(answer) {
      const value = answer.value.trim();
      if (COSTS.includes(answer.name) && value && !positivePrice(value)) return "Enter an amount above zero with up to two decimal places.";
      if (answer.required && missingAnswer(value)) return "Enter an answer to continue.";
    },
    onStep(step) {
      const summary = step.querySelector("dl");
      if (!summary) return;
      showAnswers(summary, [
        ["Product", `${input("product_name").value} · ${input("style_code").value}`],
        ["Size", [input("size").value, input("size_system").value].filter(Boolean).join(" · ")],
        ["Item type", input("item_type").value],
        ["Before tax", input("price_paid").value || "Use style price"],
        ["Final cost", input("total_cost").value || "Calculate tax automatically"],
      ]);
    },
  });
  editorGuide.goTo();
}

function controls() {
  const locked = busy || Boolean(draft.pending) || Boolean(editedId);
  form.hidden = Boolean(editedId || reviewed);
  for (const key of [...keys, "store_choice"]) field(key).disabled = locked || !rowCount(current.rows);
  next.disabled = busy || Boolean(editedId) || Boolean(reviewed) || !rowCount(draft.rows);
  previous.disabled = locked;
  $("#batch-duplicates").hidden = !reviewed;
  $("#batch-confirm").disabled = busy;
  discard.hidden = Boolean(draft.pending);
  discard.disabled = busy;
  guide.refresh();
}

function requestSizes(row) {
  const productId = row.catalog.product_id;
  if (sizeCatalog.has(productId)) return;
  sizeCatalog.set(productId, { loading: true });
  void (async () => {
    try {
      const result = await send("sizes", { gtin: row.code.gtin });
      if (result.product_id !== productId || !Array.isArray(result.sizes) || result.sizes.length > 250) {
        throw new Error("Catalog sizes are unavailable.");
      }
      const variants = result.sizes.filter(variant => uuid.test(variant?.variant_id) &&
        typeof variant.size === "string" && variant.size.trim() && typeof variant.size_system === "string");
      sizeCatalog.set(productId, { variants });
    } catch {
      sizeCatalog.set(productId, { variants: [] });
    }
    if (activeCatalog?.catalog.product_id === productId) drawSizeGrid();
  })();
}

function availableSizes() {
  const record = sizeCatalog.get(activeCatalog?.catalog.product_id);
  const variants = stylePurchase ? draft.styleSizes : record?.variants || [];
  const options = new Map(variants.map(variant =>
    [sizeKey(variant.size), { label: variant.size, variant, rows: [] }]));
  for (const row of current.rows) {
    if (!row.details?.size) continue;
    const key = sizeKey(row.details.size);
    if (!options.has(key)) options.set(key, { label: row.details.size, rows: [] });
    options.get(key).rows.push(row);
  }
  return [...options].sort(([, a], [, b]) => collator.compare(a.label, b.label));
}

function adjustSize(key, option) {
  if (busy || draft.pending || editedId) return;
  sizeMessage = "";
  const present = option.rows.filter(row => row.quantity);
  if (stylePurchase) {
    const existing = present[0];
    if (existing?.quantity === 5) draft.rows = draft.rows.filter(row => row !== existing);
    else if (rowCount(draft.rows) >= LIMIT) return;
    else if (existing) existing.quantity++;
    else {
      const variant = option.variant;
      if (draft.rows.length >= LIMIT) return;
      draft.rows.push({ id: window.crypto.randomUUID(), quantity: 1, price_paid: "", total_cost: "",
        details: { ...draft.rows[0].details, size: variant.size, size_system: variant.size_system } });
    }
    changeRows(current.key, key);
    return;
  }
  if (removeMode) {
    if (!present.length) return;
    const costs = new Set(present.map(row => JSON.stringify([row.price_paid, row.total_cost])));
    if (costs.size > 1) {
      sizeMessage = `Choose which size ${option.label} pair to remove in Pair details.`;
      adjustments.open = true; drawSizeGrid(); adjustments.scrollIntoView({ block: "nearest" });
      return;
    }
    present.at(-1).quantity--;
  } else {
    if (rowCount(draft.rows) >= LIMIT) return;
    const existing = option.rows.find(row => !row.price_paid && !row.total_cost);
    if (existing) existing.quantity++;
    else {
      if (draft.rows.length >= LIMIT) return;
      const template = option.rows[0];
      const variant = option.variant;
      const details = template?.details || { ...activeCatalog.details, size: variant.size, size_system: variant.size_system };
      draft.rows.push({ id: window.crypto.randomUUID(), code: template?.code || null, quantity: 1,
        details, catalog: template?.catalog || null, price_paid: "", total_cost: "",
        addedVariant: template ? template.addedVariant : {
          product_id: activeCatalog.catalog.product_id, variant_id: variant.variant_id, details: { ...details },
        } });
    }
  }
  changeRows(current.key, key);
}

function drawSizeGrid() {
  if (!current) return;
  const record = sizeCatalog.get(activeCatalog?.catalog.product_id);
  const options = availableSizes();
  const picker = $("#batch-size-picker"), add = $("#batch-size-add"), remove = $("#batch-size-remove");
  picker.hidden = !current.rows.some(row => row.details);
  const locked = busy || Boolean(draft.pending) || Boolean(editedId);
  if (!rowCount(current.rows)) removeMode = false;
  add.disabled = locked; remove.disabled = locked || !rowCount(current.rows);
  add.setAttribute("aria-pressed", String(!removeMode));
  remove.setAttribute("aria-pressed", String(removeMode));
  $("#batch-size-status").textContent = sizeMessage || (record?.loading ? "Loading catalog sizes…" : "");
  const manual = $("#batch-manual-size");
  manual.hidden = stylePurchase || Boolean(record?.loading || record?.variants?.length);
  manual.disabled = locked || draft.rows.length >= LIMIT || rowCount(draft.rows) >= LIMIT;
  sizeGrid.replaceChildren();
  for (const [key, option] of options) {
    const quantity = rowCount(option.rows);
    const button = document.createElement("button");
    button.type = "button"; button.className = "batch-size-tile";
    button.dataset.size = key;
    button.dataset.selected = String(quantity > 0);
    button.textContent = option.label;
    button.setAttribute("aria-label", stylePurchase ? `Size ${option.label}. Quantity ${quantity}` :
      `${removeMode ? "Remove" : "Add"} size ${option.label}. Quantity ${quantity}`);
    const canAdd = rowCount(draft.rows) < LIMIT &&
      (draft.rows.length < LIMIT || option.rows.some(row => !row.price_paid && !row.total_cost));
    button.disabled = locked || (stylePurchase ? quantity !== 5 && !canAdd : removeMode ? !quantity : !canAdd);
    if (quantity) {
      const badge = document.createElement("span");
      badge.className = "batch-size-badge";
      badge.textContent = String(quantity);
      button.append(badge);
    }
    button.addEventListener("click", () => adjustSize(key, option));
    sizeGrid.append(button);
  }
}

function enterSize() {
  const source = current.rows.find(row => row.details);
  if (!source) return;
  const row = { id: window.crypto.randomUUID(), code: null, catalog: null, quantity: 1,
    details: { ...source.details, size: "", size_system: "" }, price_paid: "", total_cost: "" };
  draft.rows.push(row);
  edit(row, true);
}

function syncStoreChoice() {
  const stored = purchaseSourceCode(field("store").value);
  storeChoice.value = storeOptions.includes(stored) ? stored : stored ? MANUAL_STORE : "";
}

async function loadStores() {
  try {
    const response = await fetch("/api/intake/sources", { credentials: "same-origin", cache: "no-store" });
    const result = await readInventoryResponse(response);
    if (!Array.isArray(result.purchase_sources)) return;
    storeOptions = [...new Set(result.purchase_sources.filter(source =>
      typeof source === "string" && source.trim() && source !== MANUAL_STORE))];
    const manual = storeChoice.options[storeChoice.options.length - 1];
    for (const source of storeOptions) {
      const option = document.createElement("option");
      option.value = source;
      option.textContent = purchaseSourceLabel(source);
      manual.before(option);
    }
    if (customStore.dataset.questionCurrent !== "true") syncStoreChoice();
    guide.refresh();
  } catch { /* Manual entry stays available if the source request fails. */ }
}

function render() {
  const all = groups();
  if (!all.length) {
    section.hidden = true; pageStatus.textContent = "No pairs to review.";
    return;
  }
  current = all.find(group => group.key === draft.reviewKey) || all[0];
  if (!editedId) editorHost.replaceChildren();
  section.hidden = false;
  const first = current.rows[0];
  const step = all.indexOf(current);
  $("#batch-style-name").textContent = rowName(first);
  $("#batch-style-position").hidden = stylePurchase;
  $("#batch-style-position").textContent = `${step + 1} of ${all.length}`;
  $("#batch-style-code").textContent = first.details?.style_code || "Needs details";
  const matched = current.rows.filter(belongsToCatalog);
  activeCatalog = new Set(matched.map(row => row.catalog.product_id)).size === 1 ? matched[0] : null;
  if (activeCatalog && !draft.pending) requestSizes(activeCatalog);
  photoRow = matched.find(row => row.catalog.image_url) || matched[0];
  if (photoRow && !photoRow.catalog.image_url) loadMarketPhoto(photoRow);
  else drawPhoto();
  drawSizeGrid();
  sizes.replaceChildren();
  const selectedRows = current.rows.filter(row => row.quantity);
  adjustments.hidden = stylePurchase || !selectedRows.length;
  if (selectedRows.some(row => !row.details)) adjustments.open = true;
  for (const row of selectedRows) {
    const item = document.createElement("li"), info = document.createElement("div"), title = document.createElement("strong");
    const note = document.createElement("small"), actions = document.createElement("span");
    const size = row.details?.size ? `Size ${row.details.size}` : "Needs details";
    title.textContent = size;
    note.textContent = [String(row.quantity), row.price_paid && `$${row.price_paid} before tax`,
      row.total_cost && `$${row.total_cost} final`].filter(Boolean).join(" · ");
    info.append(title);
    if (note.textContent) info.append(note);
    const locked = busy || Boolean(draft.pending);
    actions.className = "icon-actions";
    const editPair = row.details?.size
      ? action("✎", `Edit ${size}`, () => edit(row), locked)
      : action("Enter pair details", "Enter pair details", () => edit(row), locked);
    if (!row.details?.size) editPair.className = "secondary";
    actions.append(action("−", `Remove one pair, ${size}`, () => {
      sizeMessage = "";
      row.quantity--; changeRows(current.key);
    }, locked), editPair);
    item.append(info, actions);
    sizes.append(item);
  }
  const values = purchaseDetails(current);
  for (const key of keys) field(key).value = values[key] || "";
  syncStoreChoice();
  previous.hidden = !step || Boolean(draft.pending);
  showTotal(); controls();
}

function makePayload() {
  const items = draft.rows.filter(row => row.quantity).map(row => {
    const group = { key: groupKey(row) };
    const details = purchaseDetails(group);
    const item = { ...row.details, quantity: row.quantity, gtin: row.code?.gtin || "",
      location: details.store, retailer: details.store, purchase_date: details.date,
      price_paid: row.price_paid || details.price };
    if (row.total_cost) item.total_cost = row.total_cost;
    if (belongsToCatalog(row)) {
      item.stockx_product_id = row.catalog.product_id;
      item.stockx_variant_id = row.catalog.variant_id;
    } else if (row.addedVariant && DETAILS.every(key => row.addedVariant.details[key] === row.details[key])) {
      item.stockx_product_id = row.addedVariant.product_id;
      item.stockx_variant_id = row.addedVariant.variant_id;
    }
    return item;
  });
  return { request_id: draft.id, items };
}

async function send(action, body, csrf) {
  const response = await fetch(`/api/intake/batch/${action}`, {
    method: "POST", credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(45000),
    headers: { "Content-Type": "application/json", "X-Scan-Request": "1", ...(csrf ? { "X-CSRF-Token": csrf } : {}) },
    body: JSON.stringify(body),
  });
  try { return await readInventoryResponse(response); }
  catch (error) { error.status = response.status; throw error; }
}

async function save(acknowledge = false) {
  if (busy || editedId) return;
  const held = reviewed;
  busy = true; reviewed = null; render();
  status.textContent = "Checking batch…";
  try {
    const purchase = held?.purchase || draft.pending || makePayload();
    const review = held?.review || await send("review", purchase);
    if (typeof review.review_token !== "string" || !Array.isArray(review.possible_duplicates) ||
        !Array.isArray(review.existing_ids) || (review.sheet_evidence && !Array.isArray(review.sheet_evidence))) {
      throw new Error("Couldn't check the batch.");
    }
    if (!acknowledge && !review.existing_ids.length && (review.possible_duplicates.length || review.sheet_evidence?.length)) {
      reviewed = { purchase, review };
      const warnings = $("#batch-duplicate-list");
      warnings.replaceChildren();
      for (const value of [...review.possible_duplicates.slice(0, 8), ...(review.sheet_evidence || []).slice(0, 6)]) {
        const li = document.createElement("li"); li.textContent = value; warnings.append(li);
      }
      $("#batch-duplicate-summary").textContent = `Possible matches found. Are these ${rowCount(purchase.items)} extra pairs?`;
      status.textContent = "";
      return;
    }
    const recovery = draft.pending;
    draft.pending = purchase;
    if (!persist()) { draft.pending = recovery; throw new Error("Turn on device storage before saving."); }
    status.textContent = "Saving batch…";
    let result;
    try {
      result = await send("confirm", { purchase, review_token: review.review_token, acknowledge_duplicates: acknowledge }, review.csrf_token);
    } catch (error) {
      if ([400, 409].includes(error.status)) { draft.pending = recovery; persist(); }
      throw error;
    }
    const count = rowCount(purchase.items);
    if (!Array.isArray(result.inventory_ids) || result.inventory_ids.length !== count ||
        new Set(result.inventory_ids).size !== count ||
        result.inventory_ids.some(id => typeof id !== "string" || !/^INV-\d{6,}$/.test(id))) {
      throw new Error("Save reply is incomplete. Retry to check this batch.");
    }
    const pending = result.sheet?.filter(unit => unit.sheet_sync_status !== "synced").length;
    const message = `Saved ${count} ${count === 1 ? "pair" : "pairs"}.` +
      (pending ? ` Sheet update pending for ${pending}.` : pending === undefined ? " Check Sheet sync in Operations." : "");
    try { sessionStorage.setItem(stylePurchase ? SAVED_STYLE_PURCHASE : SAVED_BATCH, message); } catch {}
    saveDraft(window, null, stylePurchase);
    await navigateBatch(window, section, returnPage);
  } catch (error) {
    status.textContent = (error.name === "TimeoutError" ? "Save timed out." : error.message) +
      (draft.pending ? " Tap Retry save to check the same batch." : "");
  } finally {
    busy = false; render();
  }
}

function move(key, back = false) {
  reviewed = null; status.textContent = "";
  removeMode = false; sizeMessage = ""; adjustments.open = false; directEdit = false;
  draft.reviewKey = key;
  persist(); render();
  guide.goTo("#batch-size-question", { focus: false });
  window.scrollTo(0, 0);
  $("#batch-style-name").focus({ preventScroll: true });
  stepMotion?.cancel();
  stepMotion = animateBatchStep(window, section, { back });
}

async function initialize() {
  if (!draft?.rows.length) { pageStatus.textContent = "No pairs to review."; return; }
  const unseen = draft.pending ? [] : draft.rows.filter(row => row.code && !row.details && !row.catalogChecked);
  const skip = $("#batch-skip-lookups");
  if (unseen.length) {
    let skipped = false, pending = unseen.length;
    const incomplete = [...unseen];
    const catalog = new ProductLookups(() => {});
    pageStatus.textContent = `Looking up ${pending} scanned ${pending === 1 ? "pair" : "pairs"}…`;
    skip.hidden = false;
    skip.addEventListener("click", () => {
      skipped = true; catalog.reset();
      for (const row of incomplete) row.catalogChecked = true;
      persist(); show();
    }, { once: true });
    async function finishLookups() {
      while (!skipped && unseen.length) {
        const row = unseen.shift();
        await catalog.lookup(row.code);
        if (!skipped) {
          applyCatalog(row, catalog.records.get(row.code.key));
          persist();
          pageStatus.textContent = `Looking up ${--pending} scanned pairs…`;
        }
      }
    }
    await Promise.all([finishLookups(), finishLookups(), finishLookups()]);
    if (skipped) return;
  }
  show();
  function show() {
    skip.hidden = true;
    pageStatus.textContent = draft.pending ? "Check the last save before changing this batch." : "";
    render();
    if (draft.pending) guide.goTo("#batch-style-summary", { focus: false });
    stepMotion = animateBatchStep(window, section);
  }
}

form.addEventListener("input", event => {
  if (event.target === storeChoice) field("store").value = storeChoice.value === MANUAL_STORE ? "" : storeChoice.value;
  else if (!keys.includes(event.target.name)) return;
  draft.styleDetails[current.key] = Object.fromEntries(keys.map(key => [key, field(key).value.trim()]));
  draft.checked = draft.checked.filter(key => key !== current.key);
  reviewed = null;
  persist(); showTotal(); controls();
});
form.addEventListener("submit", event => {
  event.preventDefault();
  if (busy || editedId || reviewed) return;
  if (draft.pending) { void save(); return; }
  const hasPairs = Boolean(rowCount(current.rows));
  if (hasPairs) draft.styleDetails[current.key] = Object.fromEntries(keys.map(key => [key, field(key).value.trim()]));
  if (!draft.checked.includes(current.key)) draft.checked.push(current.key);
  const todo = groups().find(group => !draft.checked.includes(group.key));
  if (todo) move(todo.key);
  else void save();
});
previous.addEventListener("click", () => {
  const all = groups();
  const prior = all[all.findIndex(group => group.key === current.key) - 1];
  if (prior) move(prior.key, true);
});
$("#batch-confirm").addEventListener("click", () => void save(true));
$("#batch-size-add").addEventListener("click", () => { removeMode = false; sizeMessage = ""; drawSizeGrid(); });
$("#batch-size-remove").addEventListener("click", () => { removeMode = true; sizeMessage = ""; drawSizeGrid(); });
$("#batch-manual-size").addEventListener("click", enterSize);
$("#batch-cancel-confirm").addEventListener("click", () => { reviewed = null; controls(); });
$("#batch-return").addEventListener("click", event => {
  if (busy) { event.preventDefault(); return; }
  if (draft && !stylePurchase && !draft.pending) { draft.scanDone = false; persist(); }
  // Keep browser gestures for opening links in another tab.
  if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    busy = true;
    void navigateBatch(window, section.hidden ? pageStatus : section, returnPage);
  }
});
const discard = $("#discard-batch-review");
discard.hidden = !draft || Boolean(draft.pending);
discard.addEventListener("click", () => {
  if (busy || !draft || draft.pending || !window.confirm("Discard this draft?")) return;
  if (discardBatchDraft(window, draft, stylePurchase)) window.location.assign(returnPage);
  else pageStatus.textContent = "Could not discard this draft. Reload and try again.";
});
window.addEventListener("pageshow", event => { if (event.persisted) window.location.reload(); });
void initialize();
if (draft?.rows.length) void loadStores();
