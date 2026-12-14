// Product names are the interface; the selected permanent ID stays internal.
export function productLabel(unit) {
  const name = unit?.product_name || "Product name unavailable";
  return [name, unit?.size ? `Size ${unit.size}` : "", unit?.style_code || ""].filter(Boolean).join(" · ");
}

export function attachProductPicker(input, { document, send = fetch, onSelect = () => {} } = {}) {
  if (!input || input.dataset.pickerReady === "1") return null;
  input.dataset.pickerReady = "1";
  const field = document.createElement("div"), search = document.createElement("input");
  const matches = document.createElement("div"), selected = document.createElement("p");
  field.className = "product-picker"; matches.className = "product-matches";
  matches.setAttribute("role", "group"); matches.setAttribute("aria-label", "Matching products");
  selected.className = "small-note"; selected.setAttribute("aria-live", "polite");
  search.type = "search"; search.id = `${input.id}-search`; search.autocomplete = "off";
  search.placeholder = "Search product, style, size or ID"; search.maxLength = 200;
  const label = document.querySelector(`label[for="${input.id}"]`) || input.closest("label");
  if (label) {
    label.htmlFor = search.id;
    if (label.contains(input)) {
      for (const child of label.childNodes) {
        if (child.nodeType === 3 && child.textContent.trim()) { child.textContent = "Product "; break; }
      }
    } else label.textContent = "Product";
  }
  else search.setAttribute("aria-label", "Search products");
  // Existing review/confirm handlers still read the same exact identity field.
  input.type = "hidden"; input.insertAdjacentElement("afterend", field);
  field.append(search, selected, matches);
  let timer, generation = 0, controller;
  const statusFilter = input.dataset.pickerStatus;
  function select(unit) {
    ++generation; clearTimeout(timer); controller?.abort(); matches.replaceChildren();
    input.value = unit.inventory_id; search.value = productLabel(unit);
    selected.textContent = `${productLabel(unit)} · ${unit.inventory_id}`;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    onSelect(unit);
  }
  async function find(query, current) {
    controller = new AbortController();
    try {
      const statusQuery = statusFilter ? `&status=${encodeURIComponent(statusFilter)}` : "";
      const response = await send(`/api/stock?view=all&limit=12&query=${encodeURIComponent(query)}${statusQuery}`, {
        credentials: "same-origin", cache: "no-store", signal: controller.signal,
        headers: { "X-Scan-Request": "1" },
      });
      if (current !== generation) return;
      if (response.status === 401) throw new Error("Sign in again to find a product.");
      if (!response.ok || !(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Product search unavailable. Retry.");
      const result = await response.json();
      if (current !== generation) return;
      if (!Array.isArray(result.units)) throw new Error("Product search unavailable. Retry.");
      matches.replaceChildren();
      const units = statusFilter ? result.units.filter(unit => unit?.status === statusFilter) : result.units;
      for (const unit of units) {
        if (!/^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/.test(unit?.inventory_id || "")) continue;
        const button = document.createElement("button"), detail = document.createElement("small");
        button.type = "button"; button.className = "secondary product-match";
        button.textContent = productLabel(unit); detail.textContent = `${unit.status} · ${unit.inventory_id}`;
        button.append(detail); button.addEventListener("click", () => select(unit)); matches.append(button);
      }
      selected.textContent = units.length ? "Choose the matching pair." : "No matching products.";
    } catch (error) {
      if (current === generation && error.name !== "AbortError") selected.textContent = error.message;
    }
  }
  search.addEventListener("input", () => {
    const current = ++generation, query = search.value.trim();
    clearTimeout(timer); controller?.abort(); matches.replaceChildren(); selected.textContent = "";
    input.value = ""; input.dispatchEvent(new Event("input", { bubbles: true }));
    if (query) timer = setTimeout(() => void find(query, current), 200);
  });
  if (input.value) void find(input.value, generation);
  input.addEventListener("picker-reset", () => {
    search.value = "";
    search.dispatchEvent(new Event("input"));
  });
  return { select, search };
}

if (typeof document !== "undefined") {
  for (const input of document.querySelectorAll("input[data-product-picker]")) attachProductPicker(input, { document });
}
