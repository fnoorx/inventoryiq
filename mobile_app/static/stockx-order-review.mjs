import { readInventoryResponse } from "./inventory-response.mjs";

const root = document.querySelector("#stockx-order");
const $ = id => document.getElementById(id);
const orderNumber = root.dataset.order;
const base = `/api/operations/stockx-order/${encodeURIComponent(orderNumber)}`;
const choices = $("order-choices"), confirmation = $("order-confirmation"), refresh = $("order-refresh");
const add = $("order-add"), confirm = $("order-confirm"), status = $("order-status");
let reviewed, busy = false;

async function request(action, data) {
  const post = Boolean(action);
  return readInventoryResponse(await fetch(post ? `${base}/${action}` : base, {
    method: post ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
    headers: { "X-Scan-Request": "1", ...(post ? { "Content-Type": "application/json", "X-CSRF-Token": root.dataset.csrf } : {}) },
    body: post ? JSON.stringify({ ...data, scope: "business" }) : undefined,
    signal: AbortSignal.timeout(22000),
  }));
}

function showSaved(saved) {
  if (!/^INV-[0-9]{6,}$/.test(saved.inventory_id || "")) throw new Error("Check the saved order again.");
  choices.hidden = confirmation.hidden = refresh.hidden = true;
  const link = $("order-saved-pair");
  link.href = `/stock/${saved.inventory_id}`;
  link.hidden = false;
  status.textContent = saved.sheet_pending ? "Sale saved. Sheet update pending." : "Sale saved and synced.";
}

async function load() {
  if (busy) return;
  busy = true;
  choices.hidden = confirmation.hidden = refresh.hidden = true;
  status.textContent = "Checking StockX…";
  try {
    const result = await request();
    if (result.saved) { showSaved(result.saved); return; }
    const { order, pairs } = result;
    $("order-product").textContent = order.product_name || order.style_code;
    $("order-facts").textContent = `${order.style_code} · Size ${order.size} · Order ${orderNumber}`;
    status.textContent = pairs.length ? "Choose the pair that sold." : "No eligible pairs in inventory.";
    const list = $("order-pairs");
    list.replaceChildren(...pairs.map(pair => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = `${pair.inventory_id} · ${pair.location} · ${pair.purchase_date}`;
      button.addEventListener("click", () => void review(pair.inventory_id));
      return button;
    }));
    choices.hidden = false;
    if (add) add.onclick = event => {
      try {
        sessionStorage.setItem(`inventoryiq-stockx-purchase:${orderNumber}`, JSON.stringify({ gtin: "", product: {
          title: order.product_name, style_code: order.style_code, variant_value: order.size, gtin: "",
          size_system: "", product_type: order.item_type, product_id: order.product_id, variant_id: order.variant_id,
        } }));
      } catch {
        event.preventDefault();
        status.textContent = "Device storage is unavailable. You can enter the pair from Inventory.";
      }
    };
  } catch (error) {
    status.textContent = error.message;
    refresh.hidden = false;
  } finally { busy = false; }
}

async function review(inventoryId) {
  if (busy) return;
  busy = true;
  status.textContent = "Checking the pair…";
  try {
    const result = await request("review", { inventory_id: inventoryId });
    if (result.saved) { showSaved(result.saved); return; }
    reviewed = result;
    const { pair, order } = result;
    $("order-selected").textContent = `${pair.product_name} · Size ${pair.size} · ${pair.inventory_id}`;
    $("order-payout").textContent = `CAD $${order.payout} payout · ${order.sale_date} · ${order.platform}`;
    status.textContent = "";
    choices.hidden = true;
    confirmation.hidden = false;
    confirm.focus();
  } catch (error) { status.textContent = error.message; }
  finally { busy = false; }
}

confirm.addEventListener("click", async () => {
  if (busy || !reviewed) return;
  busy = true;
  confirm.disabled = true;
  status.textContent = "Recording sale…";
  try {
    showSaved((await request("confirm", { inventory_id: reviewed.pair.inventory_id, review_token: reviewed.review_token })).saved);
  } catch (error) {
    confirmation.hidden = true;
    refresh.hidden = false;
    status.textContent = `${error.message} Check the saved order before trying again.`;
  } finally { busy = false; confirm.disabled = false; }
});
$("order-back").addEventListener("click", () => {
  if (busy) return;
  reviewed = undefined; confirmation.hidden = true; choices.hidden = false;
});
refresh.addEventListener("click", () => void load());
void load();
