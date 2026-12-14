const ID = /^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/;
const GROUPS = [
  ["Product and purchase", [
    ["Product", "product_name"], ["Style", "style_code"], ["Size", "size"], ["Item type", "item_type"],
    ["Status", "status"], ["Purchased from / location", "location"], ["Purchase date (as stored)", "purchase_date"],
    ["Price paid subtotal", "price_paid", "money"], ["Final purchase cost", "total_cost", "money"],
    ["Receipt reference", "receipt_reference"], ["Source identifier", "source_identifier"],
  ]],
  ["Sheet sync and identity", [
    ["Sheet sync status", "sheet_sync_status"], ["Sheet row (reference only)", "sheet_row"],
    ["Last Sheet sync (as stored)", "sheet_synced_at"], ["Fields pending Sheet sync", "sheet_pending_fields"],
    ["Identity hold", "identity_hold"],
  ]],
  ["Saved sale and marketplace links", [
    ["Selling platform", "platform"], ["Sale date (as stored)", "sale_date"], ["Payout", "payout", "money"],
    ["Order number", "order_number"], ["StockX listing ID", "stockx_listing_id"],
    ["StockX product ID", "stockx_product_id"], ["StockX variant ID", "stockx_variant_id"],
  ]],
  ["Saved repricer and record state", [
    ["Minimum payout (floor)", "floor_override", "money"], ["Repricer blocked", "repricer_blocked", "boolean"],
    ["Repricer block reason", "repricer_block_reason"], ["Created (as stored)", "created_at"],
    ["Updated (as stored)", "updated_at"],
  ]],
];

export function validInventoryId(value) {
  return typeof value === "string" && value.length <= 100 && ID.test(value) && !/^INV-0+$/.test(value);
}

export function detailValue(unit, field, type) {
  if (unit.unavailable_fields?.includes(field)) return "Not available in this database";
  const value = unit[field];
  if (value == null || (typeof value === "string" && ["", "-", "N/A"].includes(value.trim()))) return "Not recorded";
  if (type === "boolean") return value === true ? "Yes" : value === false ? "No" : "Needs review";
  if (type === "money") {
    // Keep server Decimal strings intact; browser floats never format money.
    if (unit.currency !== "CAD" || typeof value !== "string" || !/^[0-9]+\.[0-9]{2}$/.test(value)
        || (field !== "payout" && !/[1-9]/.test(value))) return "Needs review";
    return `${unit.currency} ${value}`;
  }
  return String(value);
}

export function renderUnit(document, container, unit, expanded = new Set()) {
  container.replaceChildren();
  if (container.dataset) container.dataset.unitStatus = unit.status || "";
  const identity = document.createElement("p"); identity.textContent = `Inventory ID: ${unit.inventory_id}`; container.append(identity);
  for (const [index, [heading, fields]] of GROUPS.entries()) {
    const section = document.createElement(index === 0 ? "section" : "details");
    const title = document.createElement(index === 0 ? "h3" : "summary");
    if (index !== 0) {
      section.className = "unit-details-group";
      if (section.dataset) section.dataset.unitGroup = heading;
      section.open = expanded.has(heading);
    }
    title.textContent = heading;
    const list = document.createElement("ol"); list.className = "history stock-list";
    for (const [label, field, type] of fields) {
      const row = document.createElement("li"), content = document.createElement("div");
      const name = document.createElement("strong"), value = document.createElement("p");
      name.textContent = label; value.textContent = detailValue(unit, field, type);
      if (content.dataset && !unit.unavailable_fields?.includes(field)) content.dataset.detailField = field;
      content.append(name, value); row.append(content); list.append(row);
    }
    section.append(title, list); container.append(section);
  }
}

export async function readDetailResponse(response) {
  if (response.status === 401) throw new Error("Your sign-in expired. Reload and sign in again to view this unit.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("The server did not return inventory details. Retry shortly.");
  }
  let body;
  try { body = JSON.parse(await response.text()); }
  catch { throw new Error("The inventory details were unreadable. Retry shortly."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Invalid inventory details. Retry shortly.");
  if (!response.ok) throw new Error(typeof body.error === "string" ? body.error : "Could not read this inventory unit.");
  return body;
}

export function bootInventoryDetail({ document, fetch: send, location = globalThis.location }) {
  const $ = selector => document.querySelector(selector);
  const container = $("#unit-content"), status = $("#unit-status");
  const saleAction = $("#unit-sale-action");
  const inventoryId = (location?.pathname || "").split("/")[2];
  let generation = 0, controller, expanded = new Set();
  async function refresh() {
    const current = ++generation;
    controller?.abort();
    if (!container.hidden) {
      expanded = new Set(Array.from(container.querySelectorAll?.("details[open][data-unit-group]") || [],
        group => group.dataset.unitGroup));
    }
    container.hidden = true; container.replaceChildren();
    if (saleAction) saleAction.hidden = true;
    if (!validInventoryId(inventoryId)) { status.textContent = "Use an exact inventory ID. Return to Browse inventory to search."; return; }
    $("#unit-title").textContent = inventoryId;
    controller = new AbortController();
    const active = controller, timeout = setTimeout(() => active.abort(), 20_000);
    status.textContent = "Loading…";
    try {
      const result = await readDetailResponse(await send(`/api/stock/${encodeURIComponent(inventoryId)}`, {
        credentials: "same-origin", cache: "no-store", signal: active.signal,
      }));
      if (current !== generation) return;
      const unit = result.unit;
      if (result.read_only !== true || !["local_test", "business_readonly"].includes(result.mode)
          || !unit || unit.inventory_id !== inventoryId || unit.currency !== "CAD"
          || !Array.isArray(unit.unavailable_fields) || !unit.unavailable_fields.every(field => typeof field === "string")) {
        throw new Error("Invalid inventory details. Retry shortly.");
      }
      $("#unit-title").textContent = [unit.product_name || "Product unavailable", unit.style_code, unit.size ? `Size ${unit.size}` : null].filter(Boolean).join(" · ");
      $("#unit-context").textContent = result.mode === "local_test" ? "Test inventory, separate from the business." : "";
      renderUnit(document, container, unit, expanded); container.hidden = false;
      if (saleAction && !unit.identity_hold &&
          (unit.status === "Inventory" || (unit.status === "Sold" && unit.platform === "Direct"))) {
        saleAction.href = `/direct-sales?pair=${encodeURIComponent(inventoryId)}`;
        saleAction.textContent = unit.status === "Sold" ? "Open sale" : "Record sale";
        saleAction.hidden = false;
      }
      if (document.defaultView) document.dispatchEvent(new document.defaultView.Event("inventory-detail-rendered"));
      status.textContent = unit.cost_needs_review
        ? "Cost needs review."
        : "";
    } catch (error) {
      if (current !== generation) return;
      status.textContent = error.name === "AbortError" ? "Inventory read timed out. Refresh to retry." : error.message;
    } finally { clearTimeout(timeout); }
  }
  $("#unit-refresh").addEventListener("click", () => { void refresh(); });
  document.addEventListener?.("inventory-detail-changed", () => { void refresh(); });
  void refresh();
  return { refresh };
}

if (typeof document !== "undefined" && document.querySelector("#inventory-detail")) bootInventoryDetail({ document, fetch });
