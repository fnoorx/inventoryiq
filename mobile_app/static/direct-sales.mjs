import { guideForm, showAnswers } from "./guided-form.mjs";
import { attachProductPicker, productLabel } from "./product-picker.mjs";

const KEY = "inventoryiq-test-direct-sale-request";
const RETRY_KEY = "inventoryiq-test-direct-sale-sheet-retry";
const NET_KEY = "inventoryiq-test-net-request";
const OPTIONAL = ["platform_fee", "processing_fee", "shipping_charged", "postage_paid", "sales_tax"];
const IDS = {
  platform_fee: "sale-platform-fee", processing_fee: "sale-processing-fee",
  shipping_charged: "sale-shipping-charged", postage_paid: "sale-postage-paid",
  sales_tax: "sale-sales-tax",
};
const MONEY = /^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?$/;
const SIGNED_MONEY = /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?$/;
const INVENTORY_ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const SALE_ID = /^[0-9a-f]{32}$/;
const RETRY_STATES = ["pending", "needs_review", "retry_pending", "reconciliation_required"];
const FEE_LABELS = {
  platform_fee: "Platform fee", processing_fee: "Processing fee",
  shipping_charged: "Shipping charged to buyer", postage_paid: "Postage paid",
  sales_tax: "Sales tax collected",
};
const torontoTime = new Intl.DateTimeFormat("en-CA", {
  dateStyle: "medium", timeStyle: "short", timeZone: "America/Toronto",
});

function displayTime(value) {
  const date = new Date(value || "");
  return Number.isFinite(date.getTime()) ? `${torontoTime.format(date)} Toronto` : "Unavailable";
}
function localNow() {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}
const cad = value => typeof value !== "string" || !SIGNED_MONEY.test(value) ? "Unavailable"
  : value.startsWith("-") ? `−CAD $${value.slice(1)}` : `CAD $${value}`;
const validInventory = id => INVENTORY_ID.test(id || "") && !/^INV-0+$/.test(id);
const validSavedSale = value => SALE_ID.test(value?.sale_id || "") && validInventory(value.inventory_id);

export function salePayload(values) {
  const id = String(values.inventory_id || "").trim().toUpperCase();
  if (!validInventory(id)) throw new Error("Choose a product.");
  const when = new Date(values.sold_at);
  if (!Number.isFinite(when.getTime())) throw new Error("Choose the sale time.");
  const itemPrice = String(values.item_price || "").trim();
  if (!MONEY.test(itemPrice) || !/[1-9]/.test(itemPrice)) throw new Error("Enter the sale price (e.g. 150.00).");
  const net = String(values.net_received || "").trim();
  if (net && !SIGNED_MONEY.test(net)) throw new Error("Enter what you received (e.g. 120.55).");
  const sale = { inventory_id: id, sold_at: when.toISOString(), item_price: itemPrice,
    net_received: net || null, currency: "CAD" };
  for (const field of OPTIONAL) {
    const value = String(values[field] || "").trim();
    if (value && !MONEY.test(value)) throw new Error("Amounts must look like 12.50.");
    sale[field] = value || null;
  }
  return sale;
}

export async function readSaleReply(response) {
  if (!response || typeof response.text !== "function") throw new Error("No reply. Retry.");
  const raw = await response.text();
  let body;
  try { body = JSON.parse(raw); } catch { throw new Error("The sale reply was unreadable."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("The sale reply was invalid.");
  if (!response.ok) {
    const error = new Error(typeof body.error === "string" ? body.error : "The sale request failed.");
    error.status = response.status;
    throw error;
  }
  return body;
}

export function bootDirectSales({ document, send, crypto, storage }) {
  const $ = (selector) => document.querySelector(selector);
  const say = (message, bad = false) => { const status = $("#sale-status"); status.textContent = message; status.dataset.state = bad ? "error" : "ready"; };
  const form = $("#sale-form"), netForm = $("#net-form");
  const dom = Boolean(form?.ownerDocument);
  const params = new URLSearchParams(document.defaultView?.location.search);
  const exactPair = params.get("pair"), exactSale = params.get("sale"), exactRetry = params.get("retry");
  let scope = null, csrf = null, reviewed = null, sheetReview = null, busy = false;
  let recoverableId = null, retryRecoverableId = null, netRecoverableId = null, netReview = null;
  let pair = null, currentSale = null, editing = null, showingReview = false, payoutLater = false, payoutOpen = false;
  const pending = () => { try { return storage.getItem(KEY); } catch { return null; } };
  const retryPending = () => { try { return storage.getItem(RETRY_KEY); } catch { return null; } };
  const netPending = () => { try { return storage.getItem(NET_KEY); } catch { return null; } };
  const newRequestId = () => {
    if (!crypto || typeof crypto.randomUUID !== "function") throw new Error("Reload over HTTPS.");
    const id = crypto.randomUUID().replaceAll("-", "");
    if (!/^[0-9a-f]{32}$/.test(id)) throw new Error("Reload over HTTPS.");
    return id;
  };
  const values = () => {
    const fields = { inventory_id: $("#sale-inventory-id").value, sold_at: $("#sale-time").value,
      item_price: $("#sale-item-price").value, net_received: $("#sale-net-received").value };
    for (const field of OPTIONAL) fields[field] = $("#" + IDS[field]).value;
    return fields;
  };
  const request = async (path, body, writing = true) => readSaleReply(await send(path, {
    method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
    headers: { "X-Scan-Request": "1", ...(writing ? { "X-CSRF-Token": csrf, "Content-Type": "application/json" } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  }));
  const startStep = state => `#sale-${state}-step`;
  const guide = dom ? guideForm(form, {
    enterSubmits: true,
    paused: () => busy || Boolean(pending() && recoverableId !== pending()),
    available(step) {
      if (editing) return step.id === `sale-${editing}-step`;
      return pair ? ["sale-price-step", "sale-payout-step"].includes(step.id) : step.id === "sale-pair-step";
    },
    validate(input) {
      const value = input.value.trim();
      if (input.id === "sale-item-price" && (!MONEY.test(value) || !/[1-9]/.test(value))) return "Enter a positive CAD sale price.";
      if (input.id === "sale-net-received" && value && !SIGNED_MONEY.test(value)) return "Enter the payout in CAD with up to two decimal places.";
      if (Object.values(IDS).includes(input.id) && value && !MONEY.test(value)) return "Enter a CAD amount with up to two decimal places.";
      return "";
    },
  }) : null;
  const netGuide = dom ? guideForm(netForm, {
    enterSubmits: true,
    paused: () => busy || Boolean(netPending() && netRecoverableId !== netPending()),
    validate: input => SIGNED_MONEY.test(input.value.trim()) ? "" : "Enter the payout in CAD with up to two decimal places.",
  }) : null;
  const picker = dom ? attachProductPicker($("#sale-inventory-id"), { document, send, onSelect: choosePair }) : null;
  if (dom) $("#sale-pair-step label").textContent = "Which pair sold?";

  function renderEntry() {
    if (!dom) return;
    $("#sale-selected").hidden = !pair;
    $("#sale-change-product").hidden = showingReview;
    $("#sale-change-product").disabled = busy;
    form.hidden = showingReview;
    form.inert = busy;
    $("#sale-form-actions").hidden = !pair;
    $("#sale-review-panel").hidden = !showingReview;
    $("#sale-confirm").disabled = busy || !reviewed || !$("#sale-physical-confirmed").checked;
    $("#sale-confirm-label").hidden = !reviewed;
    $("#sale-confirm").hidden = !reviewed;
    guide.refresh();
  }
  function choosePair(unit) {
    if (!validInventory(unit?.inventory_id)) return;
    if (pair?.inventory_id !== unit.inventory_id) {
      $("#sale-item-price").value = $("#sale-net-received").value = "";
      for (const id of Object.values(IDS)) $("#" + id).value = "";
      payoutLater = false;
      $("#sale-time").value = localNow();
    }
    pair = unit; editing = null; showingReview = false; reviewed = null;
    $("#sale-product").textContent = `${productLabel(unit)} · ${unit.inventory_id}`;
    say(""); renderEntry(); guide.goTo("#sale-price-step");
  }
  function editAnswer(field) {
    if (busy) return;
    editing = field;
    showingReview = false; reviewed = null;
    say(""); renderEntry(); guide.goTo(startStep(field));
    const input = form.querySelector(`${startStep(field)} input[type=text]`);
    input?.select();
  }
  function showPayoutList(list) {
    const rows = $("#awaiting-payouts-list");
    rows.replaceChildren();
    for (const sale of list.filter(validSavedSale)) {
      const row = document.createElement("li"), link = document.createElement("a");
      link.className = "secondary";
      link.href = `/direct-sales?sale=${sale.sale_id}`;
      link.textContent = productLabel(sale);
      row.append(link); rows.append(row);
    }
    $("#awaiting-payouts").hidden = !rows.children.length;
  }
  async function refreshPayouts() {
    if (!dom || exactSale || exactRetry) return;
    try {
      const { sales } = await request("/api/direct-sales/awaiting-payout", null, false);
      if (Array.isArray(sales)) showPayoutList(sales);
    } catch { /* The exact sale can still be opened from Inventory. */ }
  }
  function showSavedSale(sale, openPayout = false) {
    currentSale = sale;
    $("#sale-controls").hidden = true;
    $("#sale-page-title").textContent = "Saved sale";
    $("#sale-page-intro").textContent = "";
    $("#saved-sale").hidden = false;
    $("#saved-sale-product").textContent = `${productLabel(sale)} · ${sale.inventory_id}`;
    const awaits = sale.state === "sold" && sale.mirror_state === "awaiting_net";
    const saleLink = $("#saved-sale-link"), shipLink = $("#ship-sale-link");
    saleLink.href = `/direct-sales?sale=${sale.sale_id}`;
    saleLink.textContent = awaits ? "Add payout" : "Open sale";
    saleLink.hidden = Boolean(exactSale || openPayout);
    if (shipLink) {
      shipLink.href = `/shipments?sale=${sale.sale_id}`;
      shipLink.hidden = sale.state !== "sold";
    }
    showAnswers($("#saved-sale-answers"), [
      ["Sold at", displayTime(sale.sold_at)], ["Sale price", cad(sale.item_price)],
      ["Payout", awaits ? "To add" : cad(sale.net_received)], ["Profit", cad(sale.profit)],
    ]);
    payoutOpen = awaits && openPayout;
    netReview = null;
    renderNet();
    if (awaits && openPayout) netGuide.goTo();
    showMirror(sale);
  }
  async function readSaleContext(path, expected) {
    const sale = await request(path, null, false);
    if (!validSavedSale(sale) || !expected(sale)) throw new Error("The saved sale didn’t match. Open it again.");
    return sale;
  }
  async function openSale(id, openPayout = false) {
    const sale = await readSaleContext(`/api/direct-sales/sales/${id}`, item => item.sale_id === id);
    showSavedSale(sale, openPayout);
    return sale;
  }
  const showMirror = (result) => {
    if (result && RETRY_STATES.includes(result.mirror_state) && validInventory(result.inventory_id)) {
      $("#sale-sheet-panel").hidden = false;
      $("#sale-sheet-inventory-id").value = result.inventory_id;
    }
  };
  const recovered = async () => {
    const id = pending();
    $("#sale-check-request").hidden = !id;
    if (!id) return false;
    try {
      const saved = await request("/api/direct-sales/requests/" + encodeURIComponent(id), null, false);
      if (!validSavedSale(saved)) throw new Error("The sale reply was invalid.");
      storage.removeItem(KEY);
      recoverableId = null;
      $("#sale-check-request").hidden = true;
      say(`Saved sale ${saved.sale_id} (${saved.inventory_id}). Sheet: ${saved.mirror_state}.`);
      showMirror(saved);
      if (dom && !exactSale && !exactRetry) {
        try { await openSale(saved.sale_id); } catch { showSavedSale(saved); }
        say(saved.mirror_state === "awaiting_net" ? "Sale saved. Payout to add later." : "Sale saved.");
      }
    } catch (error) {
      if (error.status === 404) {
        recoverableId = id;
        say("It didn't save. Review again to retry.", true);
      } else {
        say("Last sale unconfirmed. Check it first.", true);
      }
    }
    return true;
  };
  const recoveredRetry = async expectedInventory => {
    const id = retryPending();
    $("#sale-sheet-check-request").hidden = !id;
    if (!id) return false;
    try {
      const result = await request("/api/direct-sales/sheet-retry/requests/" + encodeURIComponent(id), null, false);
      if (result.scope !== scope || result.request_id !== id || !validInventory(result.inventory_id) ||
          (expectedInventory && result.inventory_id !== expectedInventory)) {
        say("Check the last Sheet retry before starting another.", true);
        return true;
      }
      if (result.result_saved === false) {
        say(`The retry for ${result.inventory_id} has no saved result yet. Check status again before retrying.`, true);
        return true;
      }
      if (result.mirror_state === "synced") {
        storage.removeItem(RETRY_KEY);
        retryRecoverableId = null;
        $("#sale-sheet-check-request").hidden = true;
        $("#sale-sheet-review-panel").hidden = true;
        say(`Sheet updated for ${result.inventory_id}.`);
      } else {
        storage.removeItem(RETRY_KEY);
        retryRecoverableId = null;
        $("#sale-sheet-check-request").hidden = true;
        say(`Review the Sheet retry for ${result.inventory_id} again.`, true);
      }
    } catch (error) {
      if (error.status === 404) {
        retryRecoverableId = id;
        say("Retry didn't save. Review again.", true);
      } else say("Last retry unconfirmed. Check it first.", true);
    }
    return true;
  };
  $("#sale-check-request").addEventListener("click", recovered);
  $("#sale-sheet-check-request").addEventListener("click", () => recoveredRetry());
  $("#sale-controls").addEventListener("input", event => {
    if (event?.target === $("#sale-net-received")) payoutLater = false;
    if (event?.target === $("#sale-physical-confirmed")) return;
    reviewed = null;
    showingReview = false;
    if (dom) renderEntry();
    else { $("#sale-review-panel").hidden = true; $("#sale-confirm").disabled = true; }
  });
  $("#sale-sheet-inventory-id").addEventListener("input", () => {
    sheetReview = null;
    $("#sale-sheet-review-panel").hidden = true;
  });
  const init = async () => {
    try {
      const config = await request("/api/direct-sales/config", null, false);
      if (config.enabled !== true || !["isolated_test", "business_rehearsal", "business"].includes(config.scope) || typeof config.csrf_token !== "string") {
        say("Not available here."); return;
      }
      scope = config.scope; csrf = config.csrf_token;
      $("#sale-controls").hidden = false;
      renderEntry();
      if (!(await recovered())) say(dom ? "" : "Enter one direct sale to review.");
      if (dom && exactSale) {
        $("#sale-controls").hidden = true;
        if (!SALE_ID.test(exactSale)) throw new Error("Open one exact saved sale.");
        await openSale(exactSale, true);
        await recoverNet(exactSale);
      } else if (dom && exactRetry) {
        $("#sale-controls").hidden = true;
        if (!validInventory(exactRetry)) throw new Error("Open one exact sale for Sheet retry.");
        const sale = await readSaleContext(`/api/direct-sales/pairs/${exactRetry}`, item => item.inventory_id === exactRetry);
        showSavedSale(sale);
        const checked = await recoveredRetry(exactRetry);
        if (RETRY_STATES.includes(sale.mirror_state) && (!checked || !retryPending())) await reviewSheetRetry();
        else if (!checked && sale.mirror_state === "synced") say("The sale is already on the Sheet.");
        else if (!checked && sale.mirror_state === "awaiting_net") say("Add the payout first.");
      } else {
        if (dom && exactPair && !currentSale) await openPair(exactPair);
        await recoveredRetry();
        await refreshPayouts();
      }
    } catch (error) { say(error.message, true); }
    finally { if (dom) renderNet(); }
  };
  async function openPair(id) {
    if (!validInventory(id)) throw new Error("Open one exact pair from Inventory.");
    const { unit } = await request(`/api/stock/${id}`, null, false);
    if (unit?.inventory_id !== id || unit.identity_hold) throw new Error("This pair needs review in Inventory.");
    if (unit.status === "Inventory") picker.select(unit);
    else if (unit.status === "Sold" && unit.platform === "Direct") {
      $("#sale-controls").hidden = true;
      const sale = await readSaleContext(`/api/direct-sales/pairs/${id}`, item => item.inventory_id === id);
      showSavedSale(sale, true);
      await recoverNet(sale.sale_id);
    } else throw new Error("This pair is unavailable for a direct sale.");
  }
  async function reviewSale(event) {
    event?.preventDefault();
    if (busy || (pending() && recoverableId !== pending())) {
      say("Check the last request first.", true); return;
    }
    if (dom && (!pair || pair.inventory_id !== $("#sale-inventory-id").value)) return;
    if (dom && !$("#sale-net-received").value.trim() && !payoutLater) {
      say("Enter the payout or choose Add payout later.", true);
      $("#sale-net-received").focus();
      return;
    }
    busy = true; reviewed = null; $("#sale-review-panel").hidden = true;
    renderEntry();
    try {
      const sale = salePayload(values());
      const result = await request("/api/direct-sales/review", { scope: scope, sale });
      const view = result.preview;
      if (!view || view.inventory_id !== sale.inventory_id) throw new Error("Review didn't match. Try again.");
      const detail = $("#sale-review-details"); detail.replaceChildren();
      if (dom) {
        showAnswers($("#sale-review-answers"), [
          ["Sold at", displayTime(sale.sold_at), "time"],
          ["Sale price", cad(view.item_price), "price"],
          ["Payout", view.net_received == null ? "Add later" : cad(view.net_received), "payout"],
          ["Cost", cad(view.total_cost)], ["Profit", cad(view.profit)],
        ], editAnswer);
        showAnswers($("#sale-review-fees"), OPTIONAL.map(field => [
          FEE_LABELS[field], sale[field] == null ? "Add" : cad(sale[field]), IDS[field].slice(5),
        ]), editAnswer);
        const holds = $("#sale-review-holds"); holds.replaceChildren();
        for (const hold of view.holds || []) {
          const line = document.createElement("p"); line.textContent = hold; holds.append(line);
        }
        holds.hidden = !holds.children.length;
      } else {
        const line = document.createElement("p");
        line.textContent = `Product: ${productLabel(result.product)} · ${view.inventory_id}`;
        detail.append(line);
      }
      reviewed = typeof result.review_token === "string" && view.ready_for_confirmation === true
        ? { sale, token: result.review_token, preview: view } : null;
      $("#sale-physical-confirmed").checked = false;
      $("#sale-confirm").disabled = !reviewed;
      $("#sale-review-panel").hidden = false;
      showingReview = true;
      say(reviewed ? "" : "On hold. Fix it, then review again.", !reviewed);
    } catch (error) { say(error.message, true); }
    finally { busy = false; renderEntry(); }
    if (dom && showingReview) $("#sale-review-title").focus();
  }
  if (dom) {
    form.addEventListener("submit", reviewSale);
    $("#sale-physical-confirmed").addEventListener("change", renderEntry);
    $("#sale-add-payout-later").addEventListener("click", () => {
      $("#sale-net-received").value = "";
      payoutLater = true;
      form.requestSubmit($("#sale-review"));
    });
    $("#sale-change-product").addEventListener("click", () => {
      if (busy) return;
      pair = null; editing = null; reviewed = null; showingReview = false;
      $("#sale-inventory-id").dispatchEvent(new document.defaultView.Event("picker-reset"));
      renderEntry(); guide.goTo("#sale-pair-step");
    });
    $("#sale-review-back").addEventListener("click", () => editAnswer("payout"));
  } else $("#sale-review").addEventListener("click", reviewSale);
  $("#sale-confirm").addEventListener("click", async () => {
    if (busy || !reviewed || !$("#sale-physical-confirmed").checked) { say("Tick the box first.", true); return; }
    if (pending() && recoverableId !== pending()) { say("Check the last request first.", true); return; }
    let id;
    try { id = recoverableId || newRequestId(); } catch (error) { say(error.message, true); return; }
    try { storage.setItem(KEY, id); } catch { say("Turn on browser storage first.", true); return; }
    $("#sale-check-request").hidden = false;
    busy = true;
    renderEntry();
    const accepted = reviewed;
    try {
      const result = await request("/api/direct-sales/confirm", {
        scope: scope, sale: accepted.sale, request_id: id, review_token: accepted.token,
      });
      if (!validSavedSale(result) || result.inventory_id !== accepted.sale.inventory_id) throw new Error("The sale reply didn’t match.");
      storage.removeItem(KEY);
      recoverableId = null;
      reviewed = null; showingReview = false; $("#sale-review-panel").hidden = true;
      $("#sale-check-request").hidden = true;
      showMirror(result);
      if (dom) {
        try { await openSale(result.sale_id); }
        catch { showSavedSale({ ...pair, ...accepted.sale, profit: accepted.preview.profit, ...result }); }
        say(result.mirror_state === "awaiting_net" ? "Sale saved. Payout to add later." : "Sale saved.");
        await refreshPayouts();
      } else say(`Saved sale ${result.sale_id} (${result.inventory_id}). Sheet: ${result.mirror_state}.`);
    } catch (error) { say(`${error.message} Check the saved request before retrying.`, true); }
    finally { busy = false; renderEntry(); }
  });
  async function reviewSheetRetry() {
    if (busy || (retryPending() && retryRecoverableId !== retryPending())) {
      say("Check the last Sheet retry first.", true); return;
    }
    const inventory_id = $("#sale-sheet-inventory-id").value.trim().toUpperCase();
    if (!/^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/.test(inventory_id)) { say("Enter one exact Inventory ID.", true); return; }
    busy = true; sheetReview = null; $("#sale-sheet-review-panel").hidden = true;
    try {
      const result = await request("/api/direct-sales/sheet-retry/review", { scope: scope, inventory_id });
      if (result.inventory_id !== inventory_id || typeof result.review_token !== "string") throw new Error("Review didn't match. Try again.");
      sheetReview = { inventory_id, token: result.review_token };
      $("#sale-sheet-review-details").textContent = `Update sale ${result.sale_id} (${inventory_id}) on the Sheet. Now: ${result.mirror_state}.`;
      $("#sale-sheet-review-panel").hidden = false;
      say("");
    } catch (error) { say(error.message, true); }
    finally { busy = false; }
  }
  $("#sale-sheet-review").addEventListener("click", reviewSheetRetry);
  $("#sale-sheet-confirm").addEventListener("click", async () => {
    if (busy || !sheetReview || (retryPending() && retryRecoverableId !== retryPending())) {
      say("Review first.", true); return;
    }
    let id;
    try { id = retryRecoverableId || newRequestId(); storage.setItem(RETRY_KEY, id); }
    catch (error) { say(error.message || "Turn on browser storage first.", true); return; }
    $("#sale-sheet-check-request").hidden = false;
    busy = true;
    try {
      const result = await request("/api/direct-sales/sheet-retry/confirm", {
        scope: scope, inventory_id: sheetReview.inventory_id,
        request_id: id, review_token: sheetReview.token,
      });
      if (result.scope !== scope || result.request_id !== id || result.inventory_id !== sheetReview.inventory_id ||
          result.result_saved === false) throw new Error("The Sheet retry outcome is uncertain.");
      storage.removeItem(RETRY_KEY);
      retryRecoverableId = null;
      $("#sale-sheet-check-request").hidden = true;
      sheetReview = null; $("#sale-sheet-review-panel").hidden = true;
      say(`Sheet for ${result.inventory_id}: ${result.mirror_state}.`, result.mirror_state !== "synced");
    } catch (error) { say(`${error.message} Check the saved Sheet retry before trying again.`, true); }
    finally { busy = false; }
  });
  function renderNet() {
    const waiting = Boolean(netPending() && netRecoverableId !== netPending());
    const showReview = Boolean(netReview && !waiting);
    netForm.hidden = !payoutOpen || showReview || waiting;
    netForm.inert = busy;
    $("#net-panel").hidden = !showReview;
    $("#net-confirm").disabled = busy || !netReview;
    $("#net-back").disabled = busy;
    $("#net-check").hidden = !netPending();
    $("#net-check").disabled = busy;
    netGuide.refresh();
  }
  async function showSavedPayout(result) {
    if (!validSavedSale(result)) throw new Error("The payout reply was invalid.");
    storage.removeItem(NET_KEY);
    netRecoverableId = null;
    try { await openSale(result.sale_id); }
    catch {
      if (currentSale?.sale_id === result.sale_id) {
        showSavedSale({ ...currentSale, mirror_state: result.mirror_state, net_received: result.amount, profit: result.profit });
      } else showMirror(result);
    }
    say("Payout saved. The Sheet update is pending.");
    await refreshPayouts();
  }
  async function recoverNet(expectedSale) {
    const id = netPending();
    if (busy || !SALE_ID.test(id || "")) return;
    busy = true; renderNet();
    try {
      const result = await request(`/api/direct-sales/net/requests/${id}`, null, false);
      if (expectedSale && result?.sale_id !== expectedSale) {
        say("Check the last payout before starting another.", true);
        return;
      }
      await showSavedPayout(result);
    } catch (error) {
      if (error.status === 404) {
        netRecoverableId = id;
        say("No saved payout yet. Review to retry the same request.", true);
      } else say("Payout status is unavailable. Check again.", true);
    } finally { busy = false; renderNet(); }
  }
  if (dom) {
    netForm.addEventListener("submit", async event => {
      event.preventDefault();
      if (busy || !payoutOpen || (netPending() && netRecoverableId !== netPending())) return;
      busy = true; renderNet();
      const { inventory_id, sale_id } = currentSale;
      const net_received = $("#net-amount").value.trim();
      try {
        const result = await request("/api/direct-sales/net/review", { scope, inventory_id, sale_id, net_received });
        if (result.sale_id !== sale_id || result.inventory_id !== inventory_id || typeof result.review_token !== "string"
            || typeof result.net_received !== "string" || !SIGNED_MONEY.test(result.net_received)) {
          throw new Error("The payout review didn’t match this sale.");
        }
        netReview = { inventory_id, sale_id, net_received, review_token: result.review_token };
        showAnswers($("#net-summary"), [["Payout", cad(result.net_received)], ["Profit", cad(result.profit)]]);
        say("");
      } catch (error) { say(error.message, true); }
      finally { busy = false; renderNet(); }
      if (netReview) $("#net-review-title").focus();
    });
    $("#net-back").addEventListener("click", () => {
      if (busy) return;
      netReview = null; renderNet(); say(""); netGuide.goTo();
    });
    $("#net-confirm").addEventListener("click", async () => {
      if (busy || !netReview || (netPending() && netRecoverableId !== netPending())) return;
      const savedReview = netReview;
      let id;
      try { id = netRecoverableId || newRequestId(); storage.setItem(NET_KEY, id); }
      catch { say("Turn on browser storage to save the payout.", true); return; }
      netRecoverableId = null; busy = true; renderNet();
      try {
        const result = await request("/api/direct-sales/net/confirm", { scope, ...savedReview, request_id: id });
        if (result.sale_id !== savedReview.sale_id || result.inventory_id !== savedReview.inventory_id) {
          throw new Error("The payout reply didn’t match this sale.");
        }
        await showSavedPayout(result);
      } catch (error) { say(`${error.message} Check payout status first.`, true); }
      finally { busy = false; renderNet(); }
    });
    $("#net-check").addEventListener("click", () => recoverNet());
  }
  return { ready: init() };
}

if (typeof document !== "undefined" && document.querySelector("#sale-status")) {
  bootDirectSales({ document, send: fetch, crypto: globalThis.crypto, storage: sessionStorage });
}
