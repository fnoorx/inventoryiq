import { discardBatchDraft, loadDraft, purchaseSourceCode, purchaseSourceLabel, saveDraft, SAVED_STYLE_PURCHASE, STYLE_PURCHASE_URL, styleSizeOptions } from "./batch-intake.mjs";
import { suggestedTax, calculatedCost } from "./purchase-tax.mjs";
import { applyIntakeLabels, intakeText } from "./intake-mode.mjs";
import { readInventoryResponse } from "./inventory-response.mjs";
import { guideForm, missingAnswer, positivePrice, showAnswers } from "./guided-form.mjs";
import { validGtin } from "./scan-state.mjs";
import { imageUrl } from "./seller-market.mjs";
export { readInventoryResponse } from "./inventory-response.mjs";

const DRAFT_KEY = "inventoryiq-phone-purchase-v1";
const PRODUCT_KEY = "inventoryiq-intake-product";
const CONTINUE_PURCHASE_KEY = "inventoryiq-continue-purchase";
const FIELDS = ["product_name", "style_code", "size", "size_system", "item_type", "purchased_from", "source_custom", "purchase_date", "quantity", "price_paid", "total_cost", "tax_choice", "gtin", "receipt_reference"];
const catalogTypes = new Map([
  ["sneakers", "Footwear"], ["footwear", "Footwear"], ["shoes", "Footwear"],
  ["streetwear", "Apparel"], ["apparel", "Apparel"],
  ["accessory", "Accessory"], ["accessories", "Accessory"],
]);
const catalogItemType = type => catalogTypes.get(typeof type === "string" ? type.trim().toLowerCase() : "");
const dateFormat = new Intl.DateTimeFormat("en-CA", { dateStyle: "medium", timeZone: "UTC" });

export function purchaseFromFields(fields, requestId, catalog = null, { taxAuto = true, costAuto = true } = {}) {
  const purchase = { ...fields, request_id: requestId, quantity: Number(fields.quantity), currency: "CAD", stockx_product_id: "", stockx_variant_id: "" };
  if ("purchased_from" in fields) {
    const source = fields.purchased_from === "__custom__" ? fields.source_custom : fields.purchased_from;
    purchase.retailer = source; purchase.location = source;
    purchase.tax_mode = taxAuto ? "auto" : fields.tax_choice === "5" ? "gst" : "hst";
    purchase.cost_mode = costAuto ? "auto" : "manual";
    delete purchase.purchased_from; delete purchase.source_custom; delete purchase.tax_choice;
  }
  // Edits to product identity turn this into a manual record. Keep the optional
  // StockX association only when all reviewed identity fields still agree.
  if (catalog && purchase.product_name === catalog.title && purchase.style_code === catalog.style_code
      && purchase.size === catalog.variant_value && purchase.size_system === (catalog.size_system || "")
      && purchase.gtin === catalog.gtin) {
    purchase.stockx_product_id = catalog.product_id;
    purchase.stockx_variant_id = catalog.variant_id;
  }
  return purchase;
}

// Any possible existing unit or Sheet row must be acknowledged, unless this
// request is already saved (confirm then only returns its IDs).
export function needsAcknowledgement(review) {
  return !review.existing_ids.length && (review.possible_duplicates.length > 0 || (review.sheet_evidence || []).length > 0);
}

export function sheetNote(result) {
  if (result.mode !== "business") return "";
  if (!Array.isArray(result.sheet)) return " Sheet status unknown — check Operations.";
  const pending = result.sheet.filter(item => item.sheet_sync_status !== "synced").map(item => item.inventory_id);
  return pending.length
    ? ` Sheet not updated for ${pending.join(", ")} — retry in Operations.`
    : " Added to the Sheet.";
}

export function bootInventory({ document, window, storage, sessionStorage, fetch: send, uuid }) {
  const $ = selector => document.querySelector(selector);
  const form = $("#purchase-form");
  const orderNumber = new URLSearchParams(window.location?.search || "").get("stockx_order");
  const order = /^[A-Za-z0-9-]{1,40}$/.test(orderNumber || "") ? orderNumber : "";
  const draftKey = order ? `${DRAFT_KEY}:stockx:${order}` : DRAFT_KEY;
  const productKey = order ? `inventoryiq-stockx-purchase:${order}` : PRODUCT_KEY;
  if (order) {
    $("#return-to-stockx-order").href = `/stockx-order/${order}`;
    $("#return-to-stockx-order").hidden = false;
  }
  let requestId = uuid(), catalog = null, reviewed = null, saving = false, saved = false, storageOK = true;
  let readGeneration = 0, confirmationPending = false;
  let taxAuto = true, costAuto = true;
  let legacyFields = null;
  // "business" only when the signed-in app injected live intake; its
  // session-bound token accompanies the confirming write.
  let mode = "local_test", csrf = null;
  let guide, quick = false, directEdit = "";
  const field = name => form.elements.namedItem(name);
  const status = (message, error = false) => {
    $("#intake-status").textContent = message;
    $("#intake-status").classList.toggle("error", error);
  };
  const values = () => Object.fromEntries(FIELDS.map(name => [name, field(name).value.trim()]));
  const styleIntake = $("#style-intake"), resumeStyle = $("#resume-style-purchase");
  const discardStyle = $("#discard-style-purchase"), discardPurchase = $("#discard-purchase");
  const hasPurchaseDraft = () => Boolean(catalog || legacyFields || !taxAuto || !costAuto ||
    FIELDS.some(name => {
      const defaults = { item_type: "Footwear", quantity: "1", tax_choice: "13" };
      return field(name).value.trim() !== (defaults[name] || "");
    }));
  const canUseStyle = () => !order && !saving && !saved && !reviewed &&
    ["product_name", "size", "gtin"].every(name => !field(name).value.trim());
  const lock = () => {
    const styleDraft = resumeStyle && !order && loadDraft(window, true);
    if (resumeStyle) resumeStyle.hidden = !styleDraft;
    if (discardStyle) discardStyle.hidden = !styleDraft || Boolean(styleDraft.pending);
    discardPurchase.hidden = saved || confirmationPending || !hasPurchaseDraft();
    discardPurchase.disabled = saving;
    if (styleIntake) styleIntake.hidden = Boolean(styleDraft) || !canUseStyle();
    for (const name of FIELDS) field(name).disabled = saving || saved;
    $("#review-purchase").disabled = saving || saved;
    $("#confirm-purchase").disabled = saving || saved || !reviewed;
    $("#new-purchase").hidden = !saved || Boolean(order);
    $("#duplicate-ack").disabled = saving || saved;
    $("#automatic-tax").disabled = saving || saved;
    form.hidden = saved || Boolean(reviewed && needsAcknowledgement(reviewed));
    if (guide) {
      $("#scan-same-purchase").hidden = !saved || Boolean(order);
      $("#scanned-pair").hidden = !quick || saved;
      $("#scan-edit-match").disabled = saving;
    }
    guide?.refresh();
  };
  const persist = () => {
    try {
      storage.setItem(draftKey, JSON.stringify({ requestId, fields: values(), catalog, saved, taxAuto, costAuto, legacyFields, confirmationPending }));
      storageOK = true;
    } catch { storageOK = false; }
    return storageOK;
  };
  const invalidate = () => {
    reviewed = null; $("#purchase-review").hidden = true; $("#duplicate-ack").checked = false;
    lock(); persist();
  };
  const sourceOptions = (sources = []) => {
    const select = field("purchased_from"), selected = purchaseSourceCode(select.value);
    const options = [...new Set([...sources, selected].filter(value => typeof value === "string" && value.trim() && value !== "__custom__").map(purchaseSourceCode))];
    select.replaceChildren();
    for (const [value, label] of [["", "Choose purchase source"], ...options.map(value => [value, purchaseSourceLabel(value)]), ["__custom__", "Enter manually"]]) {
      const option = document.createElement("option"); option.value = value; option.textContent = label; select.append(option);
    }
    select.value = selected;
  };
  const updateTax = () => {
    const suggested = suggestedTax(values());
    if (taxAuto) field("tax_choice").value = String(suggested.rate);
    const rate = Number(field("tax_choice").value);
    const amounts = calculatedCost(field("price_paid").value.trim(), rate);
    if (costAuto) field("total_cost").value = amounts?.total || "";
    $("#tax-note").textContent = `${taxAuto ? suggested.reason : `${rate}% tax selected manually.`}${amounts ? ` Tax / pair: CAD ${amounts.tax}.` : " Enter a valid price before tax."}${costAuto ? " Final cost fills automatically." : " Final cost uses your receipt override."}`;
    $("#source-custom-label").hidden = field("purchased_from").value !== "__custom__";
    field("source_custom").required = field("purchased_from").value === "__custom__";
  };
  const request = async (path, body) => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20_000);
    try {
      const response = await send(path, {
        method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Scan-Request": "1", ...(csrf ? { "X-CSRF-Token": csrf } : {}) },
        body: body ? JSON.stringify(body) : undefined, signal: controller.signal,
      });
      try { return await readInventoryResponse(response); }
      catch (error) { error.status = response.status; throw error; }
    } catch (error) {
      if (error.name === "AbortError") throw new Error("The request timed out.");
      throw error;
    } finally { clearTimeout(timeout); }
  };
  const useMode = result => {
    if (result.mode === "business" || result.mode === "local_test") mode = result.mode;
    if (mode === "business" && typeof result.csrf_token === "string") csrf = result.csrf_token;
    // Live intake has no receipt references yet; never send a hidden value.
    if (mode === "business" && field("receipt_reference").value) { field("receipt_reference").value = ""; persist(); }
    return applyIntakeLabels(document, mode);
  };
  async function refresh() {
    const generation = ++readGeneration;
    $("#inventory-status").textContent = "Loading…";
    try {
      const result = await request("/api/inventory");
      if (generation !== readGeneration) return;
      if (!Array.isArray(result.units) || !["local_test", "business"].includes(result.mode)) throw new Error("Couldn't load saved purchases.");
      useMode(result);
      sourceOptions(result.purchase_sources || []);
      guide?.refresh();
      if (guide && $("#purchase-summary").dataset.questionCurrent === "true") {
        guide.goTo("#purchase-summary", { focus: false });
      }
      $("#inventory-list").replaceChildren();
      for (const unit of result.units) {
        const row = document.createElement("li"), content = document.createElement("div");
        const id = document.createElement("strong"), title = document.createElement("p"), detail = document.createElement("small");
        id.textContent = unit.inventory_id;
        title.textContent = `${unit.product_name} · ${unit.style_code} · ${unit.size}`;
        detail.textContent = `${unit.currency} ${unit.total_cost} final cost / pair · ${purchaseSourceLabel(unit.location)} · ${unit.purchase_date} · ${unit.status}${unit.receipt_reference ? ` · Receipt: ${unit.receipt_reference}` : ""}`;
        content.append(id, title, detail); row.append(content); $("#inventory-list").append(row);
      }
      $("#inventory-status").textContent = result.units.length ? `${result.units.length} saved pairs on this server.` : "No saved pairs yet.";
    } catch (error) {
      if (generation === readGeneration) $("#inventory-status").textContent = error.message;
    }
  }
  try {
    const draft = JSON.parse(storage.getItem(draftKey) || "null");
    if (draft && typeof draft.requestId === "string" && /^[0-9a-f-]{36}$/i.test(draft.requestId) && draft.fields && typeof draft.fields === "object") {
      requestId = draft.requestId;
      for (const name of FIELDS) if (typeof draft.fields[name] === "string") field(name).value = draft.fields[name];
      const source = draft.fields.purchased_from || draft.fields.location || draft.fields.retailer || "";
      sourceOptions(source ? [source] : []); field("purchased_from").value = purchaseSourceCode(source);
      taxAuto = draft.taxAuto !== false;
      // Old drafts had explicitly entered final amounts; preserve them.
      costAuto = typeof draft.costAuto === "boolean" ? draft.costAuto : !draft.fields.total_cost;
      legacyFields = draft.legacyFields || (!("purchased_from" in draft.fields) ? draft.fields : null);
      catalog = draft.catalog; saved = draft.saved === true;
      confirmationPending = !saved && draft.confirmationPending === true;
      status(saved ? "Saved." : confirmationPending ? "Tap Save purchase to check the last save." : "Draft restored. Save when ready.");
    }
  } catch { status("Draft couldn't be restored. Check saved purchases first.", true); }
  try {
    const product = JSON.parse(sessionStorage.getItem(productKey) || "null");
    const blankDraft = ["product_name", "style_code", "size", "gtin", "price_paid", "total_cost"].every(name => !field(name).value.trim());
    if (product && typeof product.gtin === "string" && !confirmationPending && (!storage.getItem(draftKey) || saved || blankDraft)) {
      if (saved) {
        const samePurchase = sessionStorage.getItem(CONTINUE_PURCHASE_KEY) === requestId;
        requestId = uuid(); saved = false;
        taxAuto = true; costAuto = true;
        field("price_paid").value = ""; field("total_cost").value = ""; field("quantity").value = "1";
        legacyFields = null;
        for (const name of ["product_name", "style_code", "size", "size_system", "receipt_reference"]) field(name).value = "";
        field("item_type").value = "Footwear";
        if (!samePurchase) {
          for (const name of ["purchased_from", "source_custom", "purchase_date"]) field(name).value = "";
        }
      }
      catalog = product.product || null;
      field("gtin").value = product.gtin;
      if (catalog) {
        field("product_name").value = catalog.title || "";
        field("style_code").value = catalog.style_code || "";
        field("size").value = catalog.variant_value || "";
        field("size_system").value = catalog.size_system || "";
        const category = catalogItemType(catalog.product_type);
        if (category) field("item_type").value = category;
      }
      if (persist()) {
        sessionStorage.removeItem(productKey);
        sessionStorage.removeItem(CONTINUE_PURCHASE_KEY);
      }
      status("");
    } else if (product && typeof product.gtin === "string") {
      status("Finish your unsaved purchase first; the new scan is waiting.", true);
    }
  } catch { /* Manual entry remains available if browser storage is unavailable. */ }
  function hasMatch() {
    return catalog && field("product_name").value === catalog.title &&
      field("style_code").value === catalog.style_code && field("size").value === catalog.variant_value &&
      field("gtin").value === catalog.gtin;
  }
  function updateProductCard() {
    const context = $("#purchase-price-context");
    context.hidden = true;
    if (!quick) return;
    $("#scanned-pair-name").textContent = field("product_name").value || "Scanned pair";
    $("#scanned-pair-detail").textContent = `${field("style_code").value} · Size ${field("size").value}`;
    const image = $("#scanned-pair-image"), url = hasMatch() && imageUrl(catalog.image_url);
    if (url && image.getAttribute("src") !== url) image.src = url;
    image.hidden = !url;
    const p = values(), store = p.purchased_from === "__custom__" ? p.source_custom : p.purchased_from;
    if (store && p.purchase_date) {
      const date = new Date(p.purchase_date);
      context.textContent = `${purchaseSourceLabel(store)} · ${Number.isNaN(date.getTime()) ? p.purchase_date : dateFormat.format(date)}`;
      context.hidden = false;
    }
  }
  const questionFor = name => `[name="${name}"]`;
  function editAnswer(name) {
    if (saving || saved) return;
    directEdit = name;
    const step = field(name).closest("[data-question]");
    guide.goTo(`[data-question]:has(${questionFor(name)})`);
    const answer = step.querySelector("input[type=text]");
    answer?.select();
  }
  function startQuickPurchase() {
    const p = values();
    const needed = !p.purchased_from ? "purchased_from" : p.purchased_from === "__custom__" && missingAnswer(p.source_custom)
      ? "source_custom" : !p.purchase_date ? "purchase_date" : !positivePrice(p.price_paid) ? "price_paid" : "";
    guide.goTo(needed ? `[data-question]:has(${questionFor(needed)})` : "#purchase-summary", { focus: false });
  }
  if (form.ownerDocument) {
    quick = Boolean(hasMatch());
    updateProductCard();
    $("#scanned-pair-image").addEventListener("error", event => { event.target.hidden = true; });
    const summaryStep = $("#purchase-summary");
    guide = guideForm(form, {
      paused: () => saving || saved || Boolean(reviewed && needsAcknowledgement(reviewed)),
      available(step) {
        const answer = step.querySelector("[name]");
        if (!answer) return true;
        const { name, value } = answer;
        if (name === directEdit) return true;
        if (name === "gtin") return Boolean(value && !validGtin(value));
        if (name === "receipt_reference" || name === "tax_choice") return false;
        if (name === "total_cost") return !costAuto && !positivePrice(value.trim());
        if (name === "quantity" && quick) return !answer.validity.valid;
        if (step.hasAttribute("data-identity") && quick) return answer.required && missingAnswer(value);
        return true;
      },
      nextStep(step) {
        if (!directEdit) return;
        if (step.querySelector(questionFor("purchased_from")) && field("purchased_from").value === "__custom__") {
          return $("#source-custom-label");
        }
        return summaryStep;
      },
      backStep(step) { return directEdit && step !== summaryStep ? summaryStep : undefined; },
      validate(input) {
        const value = input.value.trim();
        if (["price_paid", "total_cost"].includes(input.name) && !positivePrice(value)) return "Enter an amount above zero with up to two decimal places.";
        if (input.name === "gtin" && value && !validGtin(value)) return "Enter a valid UPC or EAN, or leave this blank.";
        if (["product_name", "style_code", "size", "source_custom"].includes(input.name) && input.required && missingAnswer(value)) return "Enter an answer to continue.";
      },
      onStep(step) {
        if (step !== summaryStep) return;
        directEdit = "";
        const p = values();
        const amount = value => value ? `CAD $${value}` : "Enter amount";
        showAnswers(step.querySelector("dl"), [
          ...(!quick ? [["Product", p.product_name || "Enter name", "product_name"]] : []),
          ["Store", purchaseSourceLabel(p.purchased_from === "__custom__" ? p.source_custom : p.purchased_from) || "Choose store", "purchased_from"],
          ["Purchase date", p.purchase_date || "Choose date", "purchase_date"],
          ["Quantity", p.quantity, "quantity"],
          ["Before tax / pair", amount(p.price_paid), "price_paid"],
          ["Final cost / pair", amount(p.total_cost), "total_cost"],
        ], editAnswer);
        showAnswers(step.querySelector("details dl"), [
          ["Style code", p.style_code || "Enter style", "style_code"], ["Size", p.size || "Enter size", "size"],
          ["Item type", p.item_type, "item_type"], ["Tax rate", `${p.tax_choice}%`, "tax_choice"],
          ["Barcode", p.gtin || "Add barcode", "gtin"],
          ...(mode !== "business" ? [["Receipt reference", p.receipt_reference || "Add reference", "receipt_reference"]] : []),
        ], editAnswer);
        guide?.refresh();
      },
    });
    if (styleIntake) {
      const lookupForm = $("#style-lookup-form");
      const identifier = lookupForm.elements.namedItem("identifier");
      const submit = lookupForm.querySelector('button[type="submit"]');
      const lookupStatus = $("#style-lookup-status");
      const matchPanel = $("#style-match");
      const typeLabel = $("#style-match-item-type"), typeChoice = typeLabel.querySelector("select");
      let match = null, lookupVersion = 0;
      const clearLookup = () => {
        lookupVersion++;
        match = null;
        submit.disabled = false;
        lookupStatus.textContent = "";
        matchPanel.hidden = true;
      };
      const styleCode = () => identifier.value.trim().toUpperCase();
      const validStyle = code => !missingAnswer(code) && !code.startsWith("INV-");
      const useStyle = product => {
        const code = styleCode();
        if (!canUseStyle() || !validStyle(code)) return;
        if (product?.sizes.length) {
          const itemType = catalogItemType(product.product_type) || typeChoice.value;
          if (!itemType) {
            lookupStatus.textContent = "Choose the item type.";
            typeChoice.focus();
            return;
          }
          if (loadDraft(window, true)) { lock(); return; }
          const source = field("purchased_from").value;
          const draft = {
            version: 1, id: uuid(), styleSizes: product.sizes,
            store: source === "__custom__" ? field("source_custom").value : source,
            date: field("purchase_date").value, price: field("price_paid").value,
            rows: [{ id: uuid(), quantity: 0, price_paid: "", total_cost: "", details: {
              product_name: product.title, style_code: code, item_type: itemType, size: "", size_system: "",
            } }],
          };
          if (!saveDraft(window, draft, true)) {
            lookupStatus.textContent = "Turn on device storage before continuing.";
            return;
          }
          window.location.assign(STYLE_PURCHASE_URL);
          return;
        }
        legacyFields = null;
        catalog = null;
        field("style_code").value = code;
        field("product_name").value = product?.title || "";
        const itemType = product && catalogItemType(product.product_type);
        if (itemType) field("item_type").value = itemType;
        styleIntake.open = false;
        lookupForm.reset();
        clearLookup();
        updateTax();
        invalidate();
        status("");
        const next = product ? (itemType ? "size" : "item_type") : "product_name";
        guide.goTo(`[data-question]:has(${questionFor(next)})`);
      };
      identifier.addEventListener("input", clearLookup);
      lookupForm.addEventListener("submit", async event => {
        event.preventDefault();
        if (!canUseStyle()) return;
        clearLookup();
        const version = lookupVersion, code = styleCode();
        if (!validStyle(code)) {
          lookupStatus.textContent = "Enter a style code.";
          return;
        }
        submit.disabled = true;
        lookupStatus.textContent = "Finding product…";
        try {
          const result = await request("/api/market-search", { identifier: code, size: null, view: resumeStyle ? "catalog" : "product" });
          if (version !== lookupVersion || !canUseStyle()) return;
          const title = result.product?.title;
          if (result.status === "matched" && typeof title === "string" && title.trim() && title.length <= 240) {
            match = { title: title.trim(), sizes: resumeStyle ? styleSizeOptions(result.sizes) : [],
              product_type: result.product.product_type };
            typeLabel.hidden = !match.sizes.length || Boolean(catalogItemType(match.product_type));
            typeChoice.value = "";
            $("#style-match-name").textContent = match.title;
            matchPanel.hidden = false;
            lookupStatus.textContent = "";
          } else {
            lookupStatus.textContent = result.status === "ambiguous" ? "Multiple StockX matches." : "No exact StockX match.";
          }
        } catch (error) {
          if (version === lookupVersion) lookupStatus.textContent = error.message;
        } finally {
          if (version === lookupVersion) submit.disabled = false;
        }
      });
      $("#use-style-manually").addEventListener("click", () => {
        if (validStyle(styleCode())) useStyle(null);
        else {
          lookupStatus.textContent = "Enter a style code.";
          identifier.focus();
        }
      });
      $("#use-style-match").addEventListener("click", () => { if (match) useStyle(match); });
    }
    $("#scan-edit-match").addEventListener("click", () => editAnswer("product_name"));
    $("#scan-same-purchase").addEventListener("click", () => {
      try { sessionStorage.setItem(CONTINUE_PURCHASE_KEY, requestId); } catch {}
    });
    $("#edit-purchase-answers").addEventListener("click", () => {
      if (saving || saved) return;
      invalidate(); status(""); guide.goTo("#purchase-summary");
    });
  }
  const edited = event => {
    legacyFields = null;
    if (event.target?.name === "total_cost") costAuto = false;
    if (event.target?.name === "tax_choice") { taxAuto = false; costAuto = true; }
    updateTax(); updateProductCard(); invalidate();
  };
  form.addEventListener("input", edited);
  form.addEventListener("change", edited);
  $("#automatic-tax").addEventListener("click", () => {
    if (saving || saved) return;
    legacyFields = null; taxAuto = true; costAuto = true; updateTax(); invalidate();
    if (directEdit === "tax_choice") guide.goTo("#purchase-summary");
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || saved) return;
    invalidate();
    if (!persist()) { status("Browser storage is off. Turn it on to save.", true); return; }
    saving = true; lock(); status(intakeText(mode).checking);
    try {
      const result = await request("/api/intake/review", purchaseFromFields(legacyFields || values(), requestId, catalog, { taxAuto, costAuto }));
      if (typeof result.review_token !== "string" || !result.purchase || !Array.isArray(result.possible_duplicates) || !Array.isArray(result.existing_ids)) throw new Error("Couldn’t check for duplicates.");
      if (result.sheet_evidence !== undefined && (!Array.isArray(result.sheet_evidence) || result.sheet_evidence.some(item => typeof item !== "string"))) throw new Error("Couldn’t check for duplicates.");
      const text = useMode(result);
      reviewed = result;
      if (!needsAcknowledgement(result)) {
        await finishPurchase(false);
        return;
      }
      $("#review-summary").replaceChildren();
      const p = result.purchase;
      for (const text of [
        `${p.quantity} × ${p.product_name} · ${p.style_code} · ${p.size}`,
        `${purchaseSourceLabel(p.location)} · ${p.purchase_date}`,
        ...(p.tax_rate ? [`Tax ${p.tax_rate}% · $${p.tax_amount} per pair${p.cost_mode === "manual" ? " · cost entered manually" : ""}`] : []),
        `$${p.price_paid} before tax · $${p.total_cost} final, per pair`,
        `Total: $${result.batch_price_paid} before tax · $${result.batch_total_cost} final`,
        ...(p.receipt_reference ? [`Reference: ${p.receipt_reference}`] : []),
      ]) { const row = document.createElement("p"); row.textContent = text; $("#review-summary").append(row); }
      const duplicates = result.possible_duplicates, evidence = result.sheet_evidence || [];
      $("#duplicate-note").textContent = duplicates.length ? `Possible duplicates: ${duplicates.join(", ")}.`
        : "Possible duplicates in the Sheet (below).";
      $("#sheet-evidence").replaceChildren();
      for (const item of evidence) { const row = document.createElement("li"); row.textContent = item; $("#sheet-evidence").append(row); }
      $("#sheet-evidence").hidden = !evidence.length;
      $("#duplicate-label").hidden = false;
      $("#purchase-review").hidden = false;
      status(text.ready);
      $("#duplicate-ack").focus();
    } catch (error) { status(error.message, true); }
    finally { saving = false; lock(); }
  });
  async function finishPurchase(acknowledgeDuplicates) {
    status("Saving this purchase…");
    const previouslyPending = confirmationPending;
    confirmationPending = true;
    if (!persist()) {
      confirmationPending = previouslyPending;
      status("Browser storage is off. Turn it on to save.", true);
      return;
    }
    try {
      const result = await request("/api/intake/confirm", { purchase: reviewed.purchase, review_token: reviewed.review_token, acknowledge_duplicates: acknowledgeDuplicates });
      if (!Array.isArray(result.inventory_ids) || !result.inventory_ids.length || result.inventory_ids.some(id => !/^INV-[0-9]{6,}$/.test(id))) throw new Error("Couldn't confirm the save.");
      saved = true; confirmationPending = false; persist(); $("#purchase-review").hidden = true;
      status(`${result.created ? "Saved" : "Already saved"}: ${result.inventory_ids.join(", ")}.${sheetNote(result)}${storageOK ? "" : " (Draft not cleared; retrying is safe.)"}`);
      await refresh();
    } catch (error) {
      if ([400, 401, 403, 409].includes(error.status)) confirmationPending = previouslyPending;
      invalidate(); status(`${error.message} Tap Save purchase to retry safely.`, true);
    }
  }
  $("#confirm-purchase").addEventListener("click", async () => {
    if (saving || saved || !reviewed) return;
    if (!$("#duplicate-ack").checked) {
      status("Tick the box if these are extra pairs.", true); return;
    }
    saving = true; lock();
    try { await finishPurchase(true); }
    finally { saving = false; lock(); }
  });
  discardStyle?.addEventListener("click", () => {
    const draft = loadDraft(window, true);
    if (!draft || draft.pending || !window.confirm("Discard this style-code draft?")) return;
    if (!discardBatchDraft(window, draft, true)) { status("Could not discard this draft. Reload and try again.", true); return; }
    lock(); status("Draft discarded.");
    styleIntake.querySelector("summary").focus();
  });
  discardPurchase.addEventListener("click", () => {
    if (saving || saved || confirmationPending || !hasPurchaseDraft() || !window.confirm("Discard this purchase draft?")) return;
    try {
      const stored = JSON.parse(storage.getItem(draftKey) || "null");
      if (stored && (stored.requestId !== requestId || stored.confirmationPending || stored.saved)) {
        status("This purchase changed in another tab. Reload and check it first.", true);
        return;
      }
      sessionStorage.removeItem(productKey);
      if (!order) sessionStorage.removeItem(CONTINUE_PURCHASE_KEY);
      storage.removeItem(draftKey);
    } catch {
      status("Could not discard this draft. Reload and try again.", true);
      return;
    }
    requestId = uuid(); catalog = null; reviewed = null; legacyFields = null;
    taxAuto = true; costAuto = true; quick = false; directEdit = "";
    form.reset();
    $("#purchase-review").hidden = true;
    $("#duplicate-ack").checked = false;
    updateTax();
    if (guide) updateProductCard();
    lock(); status("Draft discarded.");
    if (guide) guide.goTo();
    else field("product_name").focus();
  });
  $("#new-purchase").addEventListener("click", () => {
    if (saving || !saved) return;
    requestId = uuid(); catalog = null; saved = false; reviewed = null;
    legacyFields = null;
    taxAuto = true; costAuto = true;
    // Retain retailer, date and location for several pairs from one purchase.
    for (const name of ["product_name", "style_code", "size", "size_system", "price_paid", "total_cost", "gtin", "receipt_reference"]) field(name).value = "";
    field("quantity").value = "1";
    field("item_type").value = "Footwear";
    try { sessionStorage.removeItem(productKey); } catch {}
    quick = false; directEdit = "";
    updateTax(); if (guide) updateProductCard();
    invalidate(); status("Ready for the next purchase.");
    if (guide) guide.goTo();
    else field("product_name").focus();
  });
  $("#refresh-inventory").addEventListener("click", refresh);
  window.addEventListener("pageshow", () => { lock(); void refresh(); });
  if (!order && resumeStyle) {
    try {
      const message = sessionStorage.getItem(SAVED_STYLE_PURCHASE);
      if (message) { status(message); sessionStorage.removeItem(SAVED_STYLE_PURCHASE); }
    } catch { /* Purchase history still shows saved pairs. */ }
  }
  updateTax(); lock();
  if (quick && !saved) startQuickPurchase();
  void refresh();
  return { refresh };
}

if (typeof document !== "undefined" && document.querySelector("#purchase-form")) {
  bootInventory({ document, window, storage: localStorage, sessionStorage, fetch, uuid: () => crypto.randomUUID() });
}
