import { readInventoryResponse } from "./inventory-response.mjs";

const UNIT_ID = /^INV-(?:\d{6}|[1-9]\d{6,})$/;
const canRemove = new Set(["Inventory", "Pending", "Consigned", "On Hold", "Personal"]);

function unitLink(document, text, href) {
  const node = document.createElement(href ? "a" : "span");
  node.textContent = text;
  if (href) node.href = href;
  return node;
}

function unitActions(document, unit, href, permissions) {
  if (!href || unit.status === "Deleted") return null;
  const actions = document.createElement("span");
  actions.className = "icon-actions";
  for (const [enabled, symbol, action, label] of [
    [permissions?.canEdit, "✎", "edit", "Edit"],
    [canRemove.has(unit.status) && permissions?.canDelete, "×", "remove", "Remove"],
  ]) {
    if (enabled !== "yes") continue;
    const target = unitLink(document, symbol, `${href}?${action}=1${action === "remove" ? "#inventory-lifecycle" : ""}`);
    target.className = "action-icon";
    target.title = `${label} ${unit.product_name || unit.inventory_id}`;
    target.setAttribute("aria-label", target.title);
    actions.append(target);
  }
  return actions.children.length ? actions : null;
}

function phoneUnit(document, unit, href, permissions, issues) {
  const row = document.createElement("li");
  const body = document.createElement("div");
  const title = unitLink(document, unit.product_name || unit.inventory_id, href);
  title.className = "stock-mobile-title";
  const identity = document.createElement("p");
  identity.className = "stock-mobile-identity";
  identity.textContent = [unit.style_code, unit.size ? `Size ${unit.size}` : "", unit.inventory_id].filter(Boolean).join(" · ");
  const status = document.createElement("p");
  status.className = "stock-mobile-status";
  status.textContent = [unit.status === "Inventory" ? "In stock" : unit.status, ...issues].filter(Boolean).join(" · ");
  body.append(title, identity, status);
  row.append(body);
  const actions = unitActions(document, unit, href, permissions);
  if (actions) row.append(actions);
  return row;
}

export function describeUnit(unit) {
  return [
    unit.total_cost == null ? "Final cost needs review" : `${unit.currency} ${unit.total_cost} final cost`,
    unit.location, unit.purchase_date, unit.status,
    unit.receipt_reference ? `Receipt: ${unit.receipt_reference}` : "",
    unit.sheet_sync_status ? `Sheet: ${unit.sheet_sync_status}` : "",
    unit.identity_hold ? `Identity needs review: ${unit.identity_hold}` : "",
  ].filter(Boolean).join(" · ");
}

export function bootStock({ document, fetch: send, location = globalThis.location }) {
  const $ = selector => document.querySelector(selector);
  const form = $("#stock-search"), list = $("#stock-list"), more = $("#stock-more");
  const phone = $("#stock-mobile-list");
  const filterCount = $("#stock-filter-count");
  const updateScroll = connectInventoryScroll(document);
  let generation = 0, controller, debounceTimer, cursor = null, loaded = 0, search = { query: "", status: "", view: "active" };
  const seen = new Set();
  async function refresh(append = false) {
    const current = ++generation;
    controller?.abort(); controller = new AbortController();
    const activeController = controller;
    const timeout = setTimeout(() => activeController.abort(), 20_000);
    if (!append) {
      search = { query: form.elements.namedItem("query").value.trim(), status: form.elements.namedItem("status").value,
        view: form.elements.namedItem("view").value || "active" };
      if (search.status && !["Inventory", "Consigned"].includes(search.status)) {
        search.view = "all"; form.elements.namedItem("view").value = "all";
      }
      if (filterCount) {
        const active = Number(Boolean(search.status)) + Number(search.view === "all");
        filterCount.textContent = String(active);
        filterCount.hidden = active === 0;
      }
      cursor = null; loaded = 0; seen.clear(); list.replaceChildren(); phone?.replaceChildren();
    }
    more.hidden = true;
    $("#stock-status").textContent = "Loading inventory…";
    try {
      const params = new URLSearchParams({ ...search, ...(append && cursor ? { after: cursor } : {}) });
      const result = await readInventoryResponse(await send(`/api/stock?${params}`, {
        credentials: "same-origin", cache: "no-store", signal: activeController.signal,
      }));
      if (current !== generation) return;
      if (!Array.isArray(result.units) || !Array.isArray(result.statuses) || !["local_test", "business_readonly"].includes(result.mode)
          || !Number.isInteger(result.total) || !Number.isInteger(result.matched)
          || !(result.next_after === null || typeof result.next_after === "string")) throw new Error("Couldn't load. Try again.");
      if (!append) {
        const select = form.elements.namedItem("status");
        select.replaceChildren();
        for (const value of ["", ...result.statuses.filter(Boolean)]) {
          const option = document.createElement("option"); option.value = value; option.textContent = value || "All statuses"; select.append(option);
        }
        select.value = search.status;
      }
      for (const unit of result.units) {
        if (seen.has(unit.inventory_id)) continue;
        seen.add(unit.inventory_id); loaded++;
        const row = document.createElement("tr");
        const idCell = document.createElement("td"), titleCell = document.createElement("td"), styleCell = document.createElement("td"), sizeCell = document.createElement("td");
        const statusCell = document.createElement("td"), locationCell = document.createElement("td"), costCell = document.createElement("td"), dateCell = document.createElement("td");
        const href = typeof unit.inventory_id === "string" && unit.inventory_id.length <= 100
          && UNIT_ID.test(unit.inventory_id) && !/^INV-0+$/.test(unit.inventory_id)
          ? `/stock/${encodeURIComponent(unit.inventory_id)}` : null;
        const issues = unit.identity_hold ? ["Check identity"] : [];
        titleCell.append(unitLink(document, unit.product_name ?? "", href));
        const actions = unitActions(document, unit, href, list.dataset);
        if (actions) titleCell.append(actions);
        styleCell.textContent = unit.style_code ?? "";
        sizeCell.textContent = unit.size ?? "";
        statusCell.textContent = [unit.status, ...issues].filter(Boolean).join(" · ");
        locationCell.textContent = unit.location ?? "";
        costCell.textContent = unit.total_cost == null ? "Needs review" : `${unit.currency} ${unit.total_cost}`;
        dateCell.textContent = unit.purchase_date ?? "";
        idCell.append(unitLink(document, unit.inventory_id, href));
        row.append(titleCell, styleCell, sizeCell, statusCell, locationCell, costCell, dateCell, idCell);
        list.append(row);
        phone?.append(phoneUnit(document, unit, href, list.dataset, issues));
      }
      cursor = result.next_after;
      more.hidden = !cursor;
      $("#stock-status").textContent = `${loaded} of ${result.matched} shown · ${result.total} total`;
      updateScroll();
    } catch (error) {
      if (current !== generation) return;
      $("#stock-status").textContent = error.name === "AbortError" ? "Timed out. Try again." : error.message;
      more.hidden = !cursor;
    } finally { clearTimeout(timeout); }
  }
  form.addEventListener("submit", event => { event.preventDefault(); clearTimeout(debounceTimer); void refresh(); });
  form.elements.namedItem("query").addEventListener("input", () => {
    ++generation; controller?.abort(); clearTimeout(debounceTimer);
    more.hidden = true;
    debounceTimer = setTimeout(() => void refresh(), 200);
  });
  for (const name of ["status", "view"]) {
    form.elements.namedItem(name).addEventListener("change", () => {
      clearTimeout(debounceTimer); void refresh();
    });
  }
  more.addEventListener("click", () => { if (cursor) void refresh(true); });
  // Operations links identify a permanent unit, never a row or arbitrary URL.
  const initialParams = new URLSearchParams(location?.search || "");
  const initialQuery = initialParams.get("query");
  if (initialParams.getAll("query").length === 1 && initialQuery && initialQuery.length <= 100 &&
      UNIT_ID.test(initialQuery) && !/^INV-0+$/.test(initialQuery)) {
    form.elements.namedItem("query").value = initialQuery;
    form.elements.namedItem("view").value = "all";
  }
  void refresh();
  return { refresh };
}

function connectInventoryScroll(document) {
  const track = document.querySelector("#stock-scrollbar");
  const spacer = document.querySelector("#stock-scrollbar-width");
  const viewport = document.querySelector(".stock-grid-scroll");
  const table = document.querySelector(".stock-grid");
  if (!track?.style || !spacer?.style || !viewport?.style || !table) return () => {};
  const update = () => {
    spacer.style.width = `${viewport.scrollWidth}px`;
    track.hidden = viewport.scrollWidth <= viewport.clientWidth + 1;
  };
  track.addEventListener("scroll", () => {
    if (viewport.scrollLeft !== track.scrollLeft) viewport.scrollLeft = track.scrollLeft;
  });
  viewport.addEventListener("scroll", () => {
    if (track.scrollLeft !== viewport.scrollLeft) track.scrollLeft = viewport.scrollLeft;
  });
  if (typeof ResizeObserver !== "undefined") {
    const observer = new ResizeObserver(update);
    observer.observe(viewport);
    observer.observe(table);
  }
  return update;
}

if (typeof document !== "undefined" && document.querySelector("#stock-search")) bootStock({ document, fetch });
