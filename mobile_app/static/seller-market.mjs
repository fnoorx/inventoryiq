const money = value => value === null || typeof value === "string" && /^\d+(?:\.\d{1,2})?$/.test(value) && Number(value) > 0;
const count = value => value === null || Number.isSafeInteger(value) && value >= 0;
const price = value => value === null ? "Not supplied" : new Intl.NumberFormat("en-CA", { style: "currency", currency: "CAD" }).format(Number(value));
const monthIndex = text => Number(text.slice(0, 4)) * 12 + Number(text.slice(5, 7)) - 1;
const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// Every month since the oldest sale shown, newest first, including months with no sales.
// The list is StockX's most recent sales, so later months are fully covered; only the oldest month can be
// cut short, and only when the list hit its limit. That month is marked "at least" (e.g. "3+").
export function monthlyRows(report) {
  const months = Array.isArray(report?.monthly_sales) ? report.monthly_sales : [];
  const limit = Number.isInteger(report?.history_limit) ? report.history_limit : 50;
  const truncated = report?.status !== "available" && report?.observed_sales_count >= limit;
  const fetched = Date.parse(report?.fetched_at);
  const current = Number.isFinite(fetched)
    ? new Intl.DateTimeFormat("en-CA", { timeZone: "America/Toronto", year: "numeric", month: "2-digit" }).format(new Date(fetched)).slice(0, 7)
    : null;
  return months.map((month, index) => {
    const count = month.complete ? month.sales_count : month.observed_sales_count;
    const atLeast = !month.complete && index === 0 && truncated;
    const name = `${MONTH_NAMES[Number(month.month.slice(5, 7)) - 1]} ${month.month.slice(0, 4)}`;
    return {
      month: month.month, label: month.month === current ? `${name} (so far)` : name, count, atLeast,
      countText: atLeast ? `${count}+` : String(count),
      average: month.complete ? month.average_sale_price : month.observed_average_sale_price,
    };
  }).reverse();
}
const keyFor = (code, product, scope) => `${code.key}:${product.product_id}:${product.variant_id}:${scope}`;

export function imageUrl(value) {
  try {
    if (typeof value !== "string" || value.length > 2048) return null;
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === "images.stockx.com" && !url.username && !url.password && !url.port && !url.hash && url.pathname.startsWith("/images/") ? url.href : null;
  } catch { return null; }
}

export async function readMarketResponse(response, code, product, scope) {
  if (response.redirected || !(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Market data unavailable. Retry.");
  let data;
  try { data = JSON.parse(await response.text()); }
  catch { throw new Error("Market data unreadable. Retry."); }
  if (!response.ok) {
    const error = new Error(typeof data?.error === "string" ? data.error : "Market data unavailable. Retry.");
    error.signInRequired = response.status === 401 && data?.sign_in_required === true;
    throw error;
  }
  if (typeof data?.gtin !== "string" || data.gtin.padStart(14, "0") !== code.key || data.product_id !== product.product_id
      || data.scope !== scope || data.viewer_context !== "SELLER" || data.currency !== "CAD" || data.market !== "CA"
      || (scope === "size" && data.variant_id !== product.variant_id && data.status !== "unavailable")
      || (scope === "product" && data.variant_id !== null)) throw new Error("Market data didn't match this pair.");
  if (!["partial", "available", "unavailable"].includes(data.status) || !count(data.observed_sales_count)
      || !money(data.observed_average_sale_price) || !Array.isArray(data.monthly_sales) || data.monthly_sales.length > 121
      || !Array.isArray(data.sales) || data.sales.length > 50) throw new Error("Market data incomplete. Retry.");
  const recent = data.last_90_days;
  if (data.status !== "unavailable" && (!recent || typeof recent.complete !== "boolean"
      || !Number.isFinite(Date.parse(recent.window_start)) || !Number.isFinite(Date.parse(recent.window_end))
      || new Date(recent.window_end) - new Date(recent.window_start) !== 90 * 86400000
      || !count(recent.observed_sales_count) || recent.observed_sales_count > data.observed_sales_count
      || !money(recent.observed_average_sale_price)
      || (recent.observed_sales_count === 0) !== (recent.observed_average_sale_price === null)
      || (recent.complete && (recent.sales_count !== recent.observed_sales_count
        || recent.average_sale_price !== recent.observed_average_sale_price))
      || (!recent.complete && (recent.sales_count !== null || recent.average_sale_price !== null)))) {
    throw new Error("The 90-day seller figures are unreadable.");
  }
  if (data.stockx_summary && (!count(data.stockx_summary.sales_count) || !money(data.stockx_summary.average_sale_price))) throw new Error("The seller summary is unreadable.");
  let previous = null;
  for (const month of data.monthly_sales) {
    if (!/^\d{4}-(?:0[1-9]|1[0-2])$/.test(month?.month) || typeof month.complete !== "boolean"
        || !count(month.sales_count) || !count(month.observed_sales_count) || !money(month.average_sale_price)
        || !money(month.observed_average_sale_price)
        || (month.observed_sales_count === 0) !== (month.observed_average_sale_price === null)) throw new Error("The monthly seller figures are unreadable.");
    // Months must be consecutive so a month with no sales can never silently disappear.
    if (previous !== null && monthIndex(month.month) !== previous + 1) throw new Error("The monthly seller figures are unreadable.");
    previous = monthIndex(month.month);
  }
  for (const sale of data.sales) {
    if (sale.currency !== "CAD" || !money(sale.price) || sale.price === null || !Number.isFinite(Date.parse(sale.sold_at))
        || typeof sale.size !== "string" || sale.size.length > 80 || (scope === "size" && sale.variant_id !== product.variant_id)) throw new Error("The seller sales list is unreadable.");
  }
  if (data.status !== "unavailable" && data.observed_sales_count !== data.sales.length) throw new Error("The seller sales count does not match its history.");
  return { ...data, image_url: imageUrl(data.image_url) };
}

export async function readLiveResponse(response, gtin) {
  if (response.status === 404) return null; // not configured on this server
  let data; try { data = await response.json(); } catch { throw new Error("Live prices unavailable."); }
  if (!response.ok) throw new Error(typeof data?.error === "string" ? data.error : "Live prices unavailable.");
  const amount = value => value === null || typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value);
  if (data?.gtin !== gtin || data.currency !== "CAD"
      || !["lowest_ask", "highest_bid", "flex_lowest_ask", "beat_us"].every(name => amount(data[name]))) {
    throw new Error("Live prices unavailable.");
  }
  return data;
}

export class SellerMarkets {
  constructor(changed) { this.changed = changed; this.records = new Map(); this.scopes = new Map(); this.live = new Map(); this.controllers = new Set(); this.epoch = 0; }
  reset() {
    this.epoch++; this.controllers.forEach(controller => controller.abort());
    this.controllers.clear(); this.records.clear(); this.scopes.clear(); this.live.clear();
  }
  async lookupLive(code) {
    if (this.live.has(code.gtin)) return;
    const epoch = this.epoch; const controller = new AbortController(); this.controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 20000);
    this.live.set(code.gtin, { state: "loading" });
    try {
      const response = await fetch("/api/market/live", { method: "POST", headers: { "Content-Type": "application/json", "X-Scan-Request": "1" },
        body: JSON.stringify({ gtin: code.gtin }), credentials: "same-origin", cache: "no-store", signal: controller.signal });
      const prices = await readLiveResponse(response, code.gtin);
      if (epoch === this.epoch) this.live.set(code.gtin, prices ? { state: "ready", prices } : { state: "off" });
    } catch {
      if (epoch === this.epoch) this.live.set(code.gtin, { state: "error" });
    } finally {
      clearTimeout(timeout); this.controllers.delete(controller);
      if (epoch === this.epoch) this.changed();
    }
  }
  async lookup(code, product, scope = "size", retry = false) {
    const key = keyFor(code, product, scope);
    if (scope === "size") void this.lookupLive(code);
    if (!retry && this.records.has(key)) return;
    if (this.records.get(key)?.state === "loading") return;
    const epoch = this.epoch;
    const controller = new AbortController(); this.controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 55000);
    this.records.set(key, { state: "loading" }); this.changed();
    try {
      const response = await fetch("/api/market", { method: "POST", headers: { "Content-Type": "application/json", "X-Scan-Request": "1" },
        body: JSON.stringify({ gtin: code.gtin, scope }), credentials: "same-origin", cache: "no-store", signal: controller.signal });
      const report = await readMarketResponse(response, code, product, scope);
      if (epoch === this.epoch) this.records.set(key, { state: "ready", report });
    } catch (error) {
      if (epoch === this.epoch) this.records.set(key, { state: "error", message: error.name === "AbortError" ? "Market data timed out. Retry." : error.message, signInRequired: error.signInRequired });
    } finally {
      clearTimeout(timeout); this.controllers.delete(controller);
      if (epoch === this.epoch) this.changed();
    }
  }
  mountImage(parent, code, product) {
    const scope = this.scopes.get(code.key) || "size";
    const record = this.records.get(keyFor(code, product, scope));
    const image = record?.report?.image_url || this.records.get(keyFor(code, product, scope === "size" ? "product" : "size"))?.report?.image_url;
    const wrapper = document.createElement("div"); wrapper.className = "product-image";
    if (image) {
      const picture = document.createElement("img"); picture.className = "shoe-image"; picture.alt = product.title;
      picture.referrerPolicy = "no-referrer"; picture.crossOrigin = "anonymous"; picture.src = image;
      picture.addEventListener("error", () => {
        const placeholder = document.createElement("p"); placeholder.className = "image-placeholder";
        placeholder.textContent = "Image unavailable"; wrapper.replaceChildren(placeholder);
      }); wrapper.append(picture);
    } else {
      const placeholder = document.createElement("p"); placeholder.className = "image-placeholder";
      placeholder.textContent = !record || record.state === "loading" ? "Loading shoe image…" : "Image unavailable";
      wrapper.append(placeholder);
    }
    parent.append(wrapper);
  }
  mount(parent, code, product) {
    const scope = this.scopes.get(code.key) || "size";
    const record = this.records.get(keyFor(code, product, scope));
    const section = document.createElement("section"); section.className = "seller-market";
    const live = this.live.get(code.gtin);
    appendLiveMarket(section, live);
    const heading = document.createElement("strong"); heading.textContent = "Recent sales · CAD"; section.append(heading);
    const controls = document.createElement("div"); controls.className = "market-scopes";
    for (const [value, label] of [["size", `This size: ${product.variant_value}`], ["product", "All sizes"]]) {
      const button = document.createElement("button"); button.type = "button"; button.className = "secondary"; button.textContent = label;
      button.setAttribute("aria-pressed", String(scope === value));
      button.addEventListener("click", () => { this.scopes.set(code.key, value); void this.lookup(code, product, value); this.changed(); }); controls.append(button);
    }
    section.append(controls);
    appendSellerSales(section, record, () => this.lookup(code, product, scope, true));
    parent.append(section);
  }
}

export function appendLiveMarket(section, live) {
  if (!live || live.state === "off") return;
  if (live.state !== "ready") {
    const status = document.createElement("p");
    status.className = "small-note";
    status.textContent = live.state === "loading" ? "Loading live prices…" : "Live prices unavailable.";
    section.append(status);
    return;
  }
  const heading = document.createElement("strong");
  heading.className = "market-price-heading";
  heading.textContent = "Live prices · CAD";
  const prices = document.createElement("dl");
  prices.className = "market-price-grid";
  for (const [label, key] of [
    ["Ask", "lowest_ask"], ["Bid", "highest_bid"], ["Flex", "flex_lowest_ask"], ["Beat US", "beat_us"],
  ]) {
    const tile = document.createElement("div");
    const name = document.createElement("dt");
    const amount = document.createElement("dd");
    name.textContent = label;
    const value = live.prices[key];
    amount.textContent = value == null ? "—" : price(value);
    if (value == null) amount.setAttribute("aria-label", "Unavailable");
    tile.append(name, amount);
    prices.append(tile);
  }
  section.append(heading, prices);
}

export function salesCount(recent) {
  const value = recent.complete ? recent.sales_count : recent.observed_sales_count;
  if (value == null) return "—";
  return recent.complete ? String(value) : `${value}+`;
}

export function appendMonthlySales(section, report, expanded = false) {
  const months = monthlyRows(report);
  if (months.length && report.sales?.length) {
    const details = document.createElement("details"); details.open = expanded; const summary = document.createElement("summary"); summary.textContent = "Monthly sales";
    const most = Math.max(1, ...months.map(month => month.count));
    details.append(summary, table(["Month", "Sales", "Avg price"], months.map(month => {
      const bar = document.createElement("meter");
      bar.setAttribute("min", "0"); bar.setAttribute("max", String(most)); bar.setAttribute("value", String(month.count));
      bar.setAttribute("aria-hidden", "true"); bar.className = "month-bar";
      const sales = document.createElement("span"); sales.className = "month-sales";
      const figure = document.createElement("span"); figure.textContent = month.countText;
      sales.append(figure, bar);
      return [month.label, sales, month.average === null ? "—" : price(month.average)];
    })));
    section.append(details);
  }
}

export function appendSellerSales(section, record, retryLookup) {
  const report = record?.report;
  if (!record || record.state === "loading" || record.state === "error" || !report || report.status === "unavailable") {
    const note = document.createElement("p"); note.className = "small-note";
    note.textContent = !record || record.state === "loading" ? "Loading sales…"
      : record.state === "error" ? record.message : report?.message || "Recent sales unavailable.";
    section.append(note);
  }
  if (report && report.status !== "unavailable") {
    const recent = report.last_90_days;
    const highlights = document.createElement("div"); highlights.className = "market-highlights";
    for (const [label, value] of [
      ["Sales · 90 days", salesCount(recent)],
      ["Avg price · 90 days", recent.observed_average_sale_price === null ? "None" : price(recent.observed_average_sale_price)],
    ]) {
      const card = document.createElement("div"); card.className = "market-metric";
      const caption = document.createElement("span"); caption.textContent = label;
      const amount = document.createElement("strong"); amount.textContent = value;
      card.append(caption, amount); highlights.append(card);
    }
    section.append(highlights);
    if (report.sales.length) {
      const latest = report.sales[0]; const last = document.createElement("p"); last.className = "market-latest";
      last.textContent = `Last sale · ${price(latest.price)} · ${new Date(latest.sold_at).toLocaleDateString("en-CA", { month: "short", day: "numeric", year: "numeric", timeZone: "America/Toronto" })}`;
      section.append(last);
    }
    appendMonthlySales(section, report, true);
    if (report.sales.length) {
      const details = document.createElement("details"); const summary = document.createElement("summary"); summary.textContent = `All ${report.sales.length} sales`;
      details.append(summary, table(["Date", "Size", "Price"], report.sales.map(sale => [new Date(sale.sold_at).toLocaleString("en-CA", { timeZone: "America/Toronto" }), sale.size, price(sale.price)]))); section.append(details);
    }
    if (report.stockx_summary) {
      const details = document.createElement("details"); const summary = document.createElement("summary"); summary.textContent = "StockX summary";
      const figures = document.createElement("p"); figures.textContent = `${report.stockx_summary.sales_count ?? "?"} sales · avg ${price(report.stockx_summary.average_sale_price)}`;
      const note = document.createElement("p"); note.className = "small-note"; note.textContent = "StockX doesn't say which period.";
      details.append(summary, figures, note); section.append(details);
    }
    if (report.fetched_at) { const time = document.createElement("p"); time.className = "market-fetched"; time.textContent = `Updated ${new Date(report.fetched_at).toLocaleString()}`; section.append(time); }
  }
  if (retryLookup && (record?.state === "error" || report?.status === "unavailable")) {
    const retry = document.createElement("button"); retry.type = "button"; retry.className = "secondary"; retry.textContent = "Retry";
    retry.addEventListener("click", retryLookup); section.append(retry);
  }
}

function table(headers, rows) {
  const wrapper = document.createElement("div"); wrapper.className = "market-table";
  const element = document.createElement("table"); const head = document.createElement("thead"); const heading = document.createElement("tr");
  for (const text of headers) { const cell = document.createElement("th"); cell.textContent = text; heading.append(cell); }
  head.append(heading); element.append(head); const body = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    for (const value of row) { const td = document.createElement("td"); if (typeof value === "object" && value !== null) td.append(value); else td.textContent = value; tr.append(td); }
    body.append(tr);
  }
  element.append(body); wrapper.append(element); return wrapper;
}
