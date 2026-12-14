import { ProductLookups, normalizeProduct } from "./product-lookup.mjs";
import { normalizeCode } from "./scan-state.mjs";

const STORAGE = "inventoryiq-purchase-batch-v1";
const STYLE_STORAGE = "inventoryiq-style-purchase-v1";
export const STYLE_PURCHASE_URL = "/batch?style_purchase=1";
export const SAVED_STYLE_PURCHASE = "inventoryiq-style-purchase-saved";
export const SAVED_BATCH = "inventoryiq-batch-saved";
export const LIMIT = 100;

export function purchaseSourceCode(source) {
  if (typeof source !== "string") return "";
  const code = source.trim().toUpperCase();
  return code === "FEED" || code === "S2" ? "S2" : source;
}

export function purchaseSourceLabel(source) {
  const code = purchaseSourceCode(source);
  return code === "S2" ? "FEED" : code;
}
export const DETAILS = ["product_name", "style_code", "size", "size_system", "item_type"];
export const COSTS = ["price_paid", "total_cost"];
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export function catalogDetails(product) {
  const itemType = { apparel: "Apparel", streetwear: "Apparel", accessory: "Accessory" };
  return { product_name: product.title, style_code: product.style_code, size: product.variant_value,
    size_system: product.size_system, item_type: itemType[product.product_type?.toLowerCase()] || "Footwear" };
}

export function styleSizeOptions(options) {
  if (!Array.isArray(options) || options.length > 250) return [];
  return options.filter(option => typeof option?.size === "string" && option.size.trim() && option.size.length <= 40 &&
    typeof option.size_system === "string" && option.size_system.length <= 40).map(({ size, size_system }) => ({ size, size_system }));
}

export function loadDraft(window, stylePurchase = false) {
  try {
    const draft = JSON.parse(window.localStorage.getItem(stylePurchase ? STYLE_STORAGE : STORAGE));
    if (draft?.version !== 1 || !UUID.test(draft.id) || !Array.isArray(draft.rows) ||
        draft.rows.length > LIMIT || !["store", "date", "price"].every(key => typeof draft[key] === "string")) return null;
    const ids = new Set();
    let count = 0;
    for (const row of draft.rows) {
      if (!UUID.test(row.id) || ids.has(row.id) || !Number.isInteger(row.quantity) || row.quantity < 0 ||
          (row.code && !normalizeCode(row.code)) || !COSTS.every(key => typeof row[key] === "string") ||
          (row.details && !DETAILS.every(key => typeof row.details[key] === "string"))) return null;
      ids.add(row.id);
      count += row.quantity;
      row.code = row.code ? normalizeCode(row.code) : null;
      row.catalog = row.code ? normalizeProduct(row.catalog, row.code.gtin) : null;
      if (row.addedVariant && (!UUID.test(row.addedVariant.product_id) || !UUID.test(row.addedVariant.variant_id) ||
          !DETAILS.every(key => typeof row.addedVariant.details?.[key] === "string"))) delete row.addedVariant;
    }
    if (count > LIMIT || (draft.pending && (draft.pending.request_id !== draft.id ||
        !Array.isArray(draft.pending.items)))) return null;
    if (!draft.styleDetails || Array.isArray(draft.styleDetails) || typeof draft.styleDetails !== "object") draft.styleDetails = {};
    if (!Array.isArray(draft.checked)) draft.checked = [];
    if (stylePurchase) {
      draft.styleSizes = styleSizeOptions(draft.styleSizes);
      if (!draft.styleSizes.length || !draft.rows[0]?.details) return null;
    }
    return draft;
  } catch { return null; }
}

export function saveDraft(window, draft, stylePurchase = false) {
  try {
    const key = stylePurchase ? STYLE_STORAGE : STORAGE;
    if (draft) window.localStorage.setItem(key, JSON.stringify(draft));
    else window.localStorage.removeItem(key);
    return true;
  } catch { return false; }
}

export function discardBatchDraft(window, draft, stylePurchase = false) {
  const current = loadDraft(window, stylePurchase);
  if (!draft || draft.pending || current?.pending || (current && current.id !== draft.id)) return false;
  return saveDraft(window, null, stylePurchase);
}

export function rowName(row) {
  return row.details?.product_name || (row.code ? `Barcode ending ${row.code.gtin.slice(-4)}` : "Manual pair");
}

export function rowCount(rows) {
  return rows.reduce((n, row) => n + row.quantity, 0);
}

export function animateBatchStep(window, element, { back = false } = {}) {
  if (!batchMotionAllowed(window, element)) return;
  return element.animate(
    [{ opacity: 0.72, transform: `translateY(${back ? -6 : 6}px)` }, { opacity: 1, transform: "translateY(0)" }],
    { duration: 190, easing: "cubic-bezier(.2,.7,.3,1)" },
  );
}

function batchMotionAllowed(window, element) {
  return !window.document.hidden && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches &&
    typeof element.animate === "function";
}

export async function navigateBatch(window, element, url) {
  if (batchMotionAllowed(window, element)) {
    const motion = element.animate([{ opacity: 1 }, { opacity: 0.45 }],
      { duration: 105, easing: "ease-in", fill: "forwards" });
    let timer;
    try {
      await Promise.race([motion.finished, new Promise(resolve => { timer = window.setTimeout(resolve, 150); })]);
    } catch { /* Keep navigation available if motion is interrupted. */ }
    finally { window.clearTimeout(timer); }
  }
  window.location.assign(url);
}

export function applyCatalog(row, record) {
  if (!record || record.state === "loading" || row.details || row.catalogChecked) return false;
  row.catalogChecked = true;
  if (record.product) {
    row.catalog = record.product;
    row.details = catalogDetails(record.product);
  }
  return true;
}

export function bootBatchIntake({ document, window, startCamera, resetScanner, refreshScanner }) {
  const $ = selector => document.querySelector(selector);
  const launch = $("#batch-start");
  if (!launch) return null;
  const list = $("#batch-list"), feedback = $("#batch-feedback"), discard = $("#batch-discard");
  let draft = loadDraft(window), active = false, savedMessage = "", latestCode = "", latestRow, leaving = false;
  const queued = new Map();
  let running = 0;

  const count = () => rowCount(draft?.rows || []);
  const label = row => rowName(row) + (row.details?.size ? ` · Size ${row.details.size}` : "");
  function note(message, vibrate = false) {
    feedback.hidden = false;
    feedback.textContent = message;
    if (vibrate) {
      try { window.navigator.vibrate?.(45); } catch {}
    }
  }

  const lookups = new ProductLookups(() => {
    let changed = false;
    for (const row of draft?.rows || []) {
      if (!applyCatalog(row, lookups.records.get(row.code?.key))) continue;
      changed = true;
      if (active && row === latestRow) note(`${label(row)} · ${count()} in batch`);
    }
    if (changed) persist();
    if (active) renderRows();
  });

  function persist() {
    if (saveDraft(window, draft)) return true;
    note("Device storage is unavailable. Keep this page open and retry.");
    return false;
  }

  function renderEntry() {
    $("#batch-back").hidden = !active;
    discard.hidden = !draft?.rows.length || Boolean(draft.pending);
    launch.hidden = active;
    launch.textContent = draft?.rows.length ? "Resume batch" : savedMessage ? "Scan another batch" : "Scan a batch";
    $("#batch-panel").hidden = !active;
    $("#scan-history").hidden = active;
    feedback.hidden = !active && !savedMessage;
  }

  function renderRows() {
    const total = count();
    $("#batch-count").textContent = `${total} ${total === 1 ? "pair" : "pairs"}`;
    discard.hidden = !draft.rows.length || Boolean(draft.pending);
    $("#batch-manual").disabled = total >= LIMIT;
    const scroll = list.scrollTop;
    list.replaceChildren();
    for (const row of draft.rows) {
      if (!row.quantity) continue;
      const item = document.createElement("li"), title = document.createElement("strong");
      const add = document.createElement("button");
      title.textContent = label(row);
      if (!row.details) {
        const status = document.createElement("small");
        status.textContent = !row.code || row.catalogChecked ? "Needs details" : "Looking up…";
        title.append(status);
      }
      add.type = "button";
      add.className = "batch-scan-qty";
      add.textContent = String(row.quantity);
      add.setAttribute("aria-label", `${row.quantity} scanned. Add another ${label(row)}`);
      add.disabled = total >= LIMIT;
      add.addEventListener("click", () => {
        if (count() >= LIMIT) return;
        row.quantity++;
        draft.checked = [];
        persist(); renderRows(); refreshScanner();
        note(`${label(row)} · ${count()} in batch`, true);
      });
      item.append(title, add);
      list.append(item);
    }
    list.scrollTop = scroll;
  }

  function pump() {
    while (running < 3 && queued.size) {
      const [key, code] = queued.entries().next().value;
      queued.delete(key);
      running++;
      void lookups.lookup(code).finally(() => { running--; pump(); });
    }
  }

  function queue(row) {
    if (row.code && !row.details && !row.catalogChecked && !lookups.records.has(row.code.key)) {
      queued.set(row.code.key, row.code);
    }
  }

  function addRow(code) {
    if (count() >= LIMIT) { note(`Batch has ${LIMIT} pairs. Finish this batch to scan more.`); return; }
    const row = { id: window.crypto.randomUUID(), code, quantity: 1, catalog: null, details: null,
      price_paid: "", total_cost: "" };
    draft.rows.push(row);
    draft.checked = [];
    latestRow = row;
    applyCatalog(row, lookups.records.get(code?.key));
    queue(row);
    persist(); renderRows(); refreshScanner();
    list.scrollTop = list.scrollHeight;
    note(`${label(row)} · ${count()} in batch`, true);
    pump();
  }

  function acceptCodes(codes, manual = false) {
    if (!active) return false;
    const candidates = new Map();
    for (const value of codes) {
      const code = normalizeCode(value);
      if (code) candidates.set(code.key, code);
    }
    if (!candidates.size) { latestCode = ""; return false; }
    if (candidates.size > 1) { note("Show one box label at a time."); return true; }
    const code = candidates.values().next().value;
    if (code.key === latestCode && !manual) return true;
    latestCode = code.key;
    const existing = draft.rows.find(row => row.code?.key === code.key);
    if (existing && existing.quantity) {
      const item = list.children[draft.rows.filter(row => row.quantity).indexOf(existing)];
      if (item) list.scrollTop += item.getBoundingClientRect().top - list.getBoundingClientRect().top;
      note(`${label(existing)} · Tap the count for another box.`);
    } else if (existing && count() < LIMIT) {
      existing.quantity = 1; draft.checked = [];
      persist(); renderRows(); refreshScanner(); note(`${label(existing)} · ${count()} in batch`, true);
    } else addRow(code);
    return true;
  }

  try {
    savedMessage = window.sessionStorage.getItem(SAVED_BATCH) || "";
    window.sessionStorage.removeItem(SAVED_BATCH);
  } catch {}
  if (savedMessage) note(savedMessage);
  launch.addEventListener("click", () => {
    if (leaving) return;
    if (!window.crypto?.randomUUID) { note("Open the HTTPS preview to scan a batch."); return; }
    if (draft?.scanDone || draft?.pending) {
      leaving = true;
      void navigateBatch(window, launch, "/batch");
      return;
    }
    resetScanner();
    draft ||= { version: 1, id: window.crypto.randomUUID(), rows: [], store: "", date: "", price: "",
      styleDetails: {}, checked: [], pending: null };
    active = true; savedMessage = "";
    note("");
    for (const row of draft.rows) queue(row);
    renderEntry(); renderRows(); pump(); refreshScanner();
    animateBatchStep(window, $("#batch-panel"));
    void startCamera();
  });
  $("#batch-back").addEventListener("click", () => {
    active = false; latestCode = ""; latestRow = null;
    persist(); renderEntry(); resetScanner();
  });
  discard.addEventListener("click", () => {
    if (leaving || !draft || draft.pending || !window.confirm("Discard this batch draft?")) return;
    if (!discardBatchDraft(window, draft)) { note("Could not discard this draft. Reload and try again."); return; }
    active = false; draft = null; latestCode = ""; latestRow = null;
    queued.clear(); lookups.reset();
    renderEntry(); resetScanner();
  });
  $("#batch-manual").addEventListener("click", () => addRow(null));
  window.addEventListener("pagehide", () => { queued.clear(); lookups.reset(); });
  window.addEventListener("pageshow", event => { if (event.persisted) window.location.reload(); });
  renderEntry();
  if (savedMessage) animateBatchStep(window, feedback);
  return {
    get active() { return active; },
    get canFinish() { return count() > 0; },
    get leaving() { return leaving; },
    acceptCodes,
    finishScanning() {
      if (leaving) return;
      if (!count()) { note("Scan or enter at least one pair."); return; }
      draft.scanDone = true;
      if (persist()) {
        leaving = true;
        void navigateBatch(window, $("#scanner"), "/batch");
      }
      else draft.scanDone = false;
    },
  };
}
