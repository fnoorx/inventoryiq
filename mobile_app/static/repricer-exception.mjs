import { guideForm, showAnswers } from "./guided-form.mjs";
import { attachProductPicker, productLabel } from "./product-picker.mjs";

const UNIT = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const REQUEST = /^[a-f0-9]{32}$/;
const MONEY = /^-?\d{1,12}(?:\.\d{1,2})?$/;
const wholeDollars = value => /^\d+(?:\.0{1,2})?$/.test(value) && /[1-9]/.test(value);
const cad = value => value.startsWith("-") ? `CAD −$${value.slice(1)}` : `CAD $${value}`;
const FINAL = ["confirmed", "failed", "held"];

export function bootPriceException({ document, send = fetch, storage = sessionStorage } = {}) {
  const $ = selector => document.querySelector(selector), root = $("#price-exception");
  if (!root) return;
  const input = $("#exception-product"), ask = $("#exception-ask"), status = $("#exception-status");
  const form = $("#exception-form"), submit = $("#exception-review");
  const panel = $("#exception-review-panel"), confirmButton = $("#exception-confirm"), recover = $("#exception-recover");
  const retry = $("#exception-retry"), link = $("#exception-recheck-link"), ack = $("#exception-acknowledge");
  const KEY = "inventoryiq-price-exception";
  let config, selected, reviewed, busy = false, mayRetry = false, needsCheck = false;
  let pending = saved();
  const guide = guideForm(form, {
    enterSubmits: true,
    paused: () => busy || Boolean(pending),
    available: step => step.id === "exception-product-step" ? !selected : Boolean(selected),
    validate: field => field === ask && !wholeDollars(field.value.trim()) ? "Enter a positive whole-dollar amount." : "",
    validateStep: step => step.id === "exception-product-step" ? "Choose a product first." : "",
  });
  const picker = attachProductPicker(input, { document, send, onSelect: chooseProduct });
  $("#exception-product-step label").textContent = "Choose a product";

  function render() {
    form.hidden = Boolean(reviewed || pending);
    panel.hidden = !reviewed || Boolean(pending);
    $("#exception-selected").hidden = !selected;
    $("#exception-change-product").hidden = Boolean(reviewed || pending);
    $("#exception-change-product").disabled = busy;
    submit.disabled = busy || !selected;
    ask.readOnly = busy;
    recover.hidden = !pending;
    recover.disabled = retry.disabled = busy;
    retry.hidden = !mayRetry || !pending;
    link.hidden = !needsCheck || $("#rc-body").hidden;
    confirmButton.disabled = busy || !reviewed || !ack.checked;
    guide.refresh();
  }
  function saved() {
    try {
      const item = JSON.parse(storage.getItem(KEY) || "null");
      return REQUEST.test(item?.request_id || "") && typeof item.review_token === "string" &&
        item.acknowledge_exception === true ? item : null;
    } catch { return null; }
  }
  async function call(path, data) {
    const headers = { "X-Scan-Request": "1" };
    if (data) Object.assign(headers, { "Content-Type": "application/json", "X-CSRF-Token": config.csrf_token });
    const response = await send(path, { method: data ? "POST" : "GET", credentials: "same-origin", cache: "no-store", headers,
      body: data ? JSON.stringify({ scope: config.scope, ...data }) : undefined });
    if (response.status === 401) throw new Error("Signed out. Sign in again.");
    if (!(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("The server reply was unavailable.");
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(result.error || "Price change failed.");
      error.status = response.status;
      throw error;
    }
    return result;
  }
  function chooseProduct(unit) {
    if (busy || pending || !UNIT.test(unit?.inventory_id || "")) return;
    root.open = true;
    if (selected?.inventory_id !== unit.inventory_id) ask.value = "";
    selected = unit; reviewed = null; ack.checked = false;
    $("#exception-name").textContent = productLabel(unit);
    status.textContent = ""; render();
    guide.goTo("#exception-ask-step");
  }
  function clearPending() {
    storage.removeItem(KEY);
    pending = null; needsCheck = mayRetry = false; reviewed = null; ack.checked = false;
  }
  function outcome(result, request) {
    if (result.request_id !== request.request_id) throw new Error("The reply could not be verified.");
    const state = result.status || result.decisions?.[0]?.live_status;
    const notes = { confirmed: "Price change verified.", failed: "StockX rejected it.",
      held: "Held. Review the price again.", prepared: "The price update needs verification.",
      submitted: "The price update needs verification.", uncertain: "The price update needs verification.",
      needs_review: "The price update needs verification." };
    if (!Object.hasOwn(notes, state)) throw new Error("The price update status could not be verified.");
    status.textContent = notes[state];
    if (FINAL.includes(state)) {
      clearPending();
      if (state === "confirmed") ask.value = "";
    } else needsCheck = true;
  }
  async function review(event) {
    event.preventDefault();
    if (busy || pending || !config?.enabled || selected?.inventory_id !== input.value) return;
    busy = true; status.textContent = "Checking listing and rules…"; render();
    try {
      const result = await call("/api/repricer-exception/review", { inventory_id: input.value, proposed_ask: ask.value.trim() });
      if (result.inventory_id !== selected.inventory_id || typeof result.review_token !== "string" || !result.review_token ||
          ![result.current_ask, result.proposed_ask, result.floor, result.estimated_net, result.estimated_profit].every(
            value => typeof value === "string" && MONEY.test(value)) ||
          !Array.isArray(result.warnings) || !result.warnings.length || !result.warnings.every(value => typeof value === "string")) {
        throw new Error("Couldn’t verify this price review. Try again.");
      }
      reviewed = result;
      $("#exception-name").textContent = productLabel(result);
      $("#exception-current-price").textContent = cad(result.current_ask);
      $("#exception-new-price").textContent = cad(result.proposed_ask);
      showAnswers($("#exception-summary"), [["Minimum ask", cad(result.floor)], ["Estimated payout", cad(result.estimated_net)],
        ["Estimated profit", cad(result.estimated_profit)]]);
      $("#exception-warnings").replaceChildren(...result.warnings.map(warning => {
        const line = document.createElement("p"); line.textContent = warning; return line;
      }));
      status.textContent = ""; ack.checked = false;
    } catch (error) { status.textContent = error.message; }
    finally { busy = false; render(); }
    if (reviewed) $("#exception-review-title").focus();
  }
  async function checkStatus(rejection) {
    const request = pending;
    try { outcome(await call(`/api/repricer-exception/requests/${request.request_id}`), request); }
    catch (error) {
      if (error.status === 404 && rejection) {
        clearPending(); status.textContent = rejection;
      } else if (error.status === 404) {
        mayRetry = true; needsCheck = false;
        status.textContent = "No saved result yet. You can retry the same reviewed update.";
      } else status.textContent = error.message;
    }
  }
  async function confirm(retrySame = false) {
    if (busy || (retrySame ? !pending || !mayRetry : pending || !reviewed || !ack.checked)) return;
    const request = retrySame ? pending : {
      request_id: crypto.randomUUID().replaceAll("-", ""), review_token: reviewed.review_token, acknowledge_exception: true,
    };
    try {
      storage.setItem(KEY, JSON.stringify(request));
    } catch {
      status.textContent = "Browser storage is needed to recover this update."; return;
    }
    pending = request; mayRetry = false; busy = true;
    status.textContent = "Updating price…"; render();
    try { outcome(await call("/api/repricer-exception/confirm", request), request); }
    catch (error) {
      if (error.status === 400 || error.status === 409) await checkStatus(error.message);
      else status.textContent = "The reply is unclear. Check request status.";
    } finally { busy = false; render(); }
    if (pending) recover.focus();
  }
  form.addEventListener("submit", event => void review(event));
  ack.addEventListener("change", render);
  confirmButton.addEventListener("click", () => void confirm());
  retry.addEventListener("click", () => void confirm(true));
  $("#exception-cancel").addEventListener("click", () => {
    if (busy || pending) return;
    reviewed = null; ack.checked = false; status.textContent = ""; render();
    guide.goTo("#exception-ask-step");
  });
  $("#exception-change-product").addEventListener("click", () => {
    if (busy || pending) return;
    selected = null; reviewed = null; ack.checked = false; status.textContent = ""; render();
    guide.goTo("#exception-product-step");
    picker.search.select();
  });
  root.addEventListener("exception-product", event => {
    if (root.hidden || busy || pending) return;
    picker.select(event.detail);
  });
  link.addEventListener("click", event => {
    event.preventDefault();
    document.dispatchEvent(new Event("repricer-open-checks"));
  });
  recover.addEventListener("click", async () => {
    if (busy || !pending) return;
    busy = true; mayRetry = false; status.textContent = "Checking saved result…"; render();
    try { await checkStatus(); } finally { busy = false; render(); }
  });
  void (async () => {
    try {
      config = await call("/api/repricer-exception/config");
      root.hidden = config.enabled !== true;
      $("#resolution-price-exception").hidden = root.hidden;
      if (pending && !root.hidden) {
        root.open = true;
        status.textContent = "Check the status of the last price update.";
      }
      render();
    }
    catch { root.hidden = true; }
  })();
}

if (typeof document !== "undefined") bootPriceException({ document });
