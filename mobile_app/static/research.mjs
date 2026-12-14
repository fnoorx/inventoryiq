import { bootFeedTrigger } from "./feed-trigger.mjs";
import { bootFeedMarket, stockxProductUrl, feedStyleCodes } from "./feed-market.mjs";
import { appendLiveMarket, appendMonthlySales, salesCount } from "./seller-market.mjs";

const $ = selector => document.querySelector(selector);
const money = value => value == null ? "Unavailable" : new Intl.NumberFormat("en-CA", {style:"currency",currency:"CAD"}).format(Number(value));

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content != null) node.textContent = String(content);
  if (className) node.className = className;
  return node;
}

function safeLink(value, hosts) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && hosts.some(host => url.hostname === host || url.hostname.endsWith(`.${host}`))
      && !url.username && !url.password && !url.port ? url.href : null;
  } catch { return null; }
}

async function jsonReply(response) {
  if (response.redirected || !(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error("Unexpected reply. Sign in again if needed.");
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.error === "string" ? data.error : "Failed. Retry.");
  return data;
}

export function renderMarket(root, result) {
  root.replaceChildren();
  if (result.status !== "matched" || !result.product) return;
  const product = result.product, report = result.market;
  if (report?.image_url) {
    const src = safeLink(report.image_url, ["images.stockx.com"]);
    if (src) {
      const img = element("img"); img.src = src; img.alt = product.title;
      img.className = "shoe-image"; img.referrerPolicy = "no-referrer"; root.append(img);
    }
  }
  const title = element("h3");
  const link = safeLink(product.stockx_url, ["stockx.com"]);
  if (link) {
    const a = element("a", product.title);
    a.href = link; a.target = "_blank"; a.rel = "noopener noreferrer";
    title.append(a);
  } else {
    title.textContent = product.title;
  }
  root.append(title);
  const size = product.variant_value ? `Size ${product.variant_value}` : null;
  root.append(element("p", [product.style_code, size, result.inventory_id].filter(Boolean).join(" · "), "small-note"));
  const live = result.live_prices;
  if (live?.currency === "CAD") {
    appendLiveMarket(root, {state: "ready", prices: live});
  } else if (Object.hasOwn(result, "live_prices")) {
    appendLiveMarket(root, {state: "error"});
  } else if (!product.variant_value && report?.status === "unavailable") {
    root.append(element("p", "Enter a size to see current StockX prices.", "small-note"));
  }
  if (!report || report.status === "unavailable") {
    root.append(element("p", report?.message || "No sales data for this product.", "status")); return;
  }
  const recent = report.last_90_days;
  if (recent) {
    const metrics = element("div", null, "market-highlights");
    for (const [label, value] of [
      ["Sales · 90 days", salesCount(recent)],
      ["Avg price · 90 days", money(recent.observed_average_sale_price)],
    ]) {
      const card = element("div", null, "market-metric"); card.append(element("span", label), element("strong", value)); metrics.append(card);
    }
    root.append(metrics);
  }
  if (report.sales?.length) {
    const last = report.sales[0];
    root.append(element("p", `Last sale · ${money(last.price)} · ${new Date(last.sold_at).toLocaleDateString("en-CA", {timeZone:"America/Toronto"})}`, "market-latest"));
  }
  appendMonthlySales(root, report);
  if (report.stockx_summary) {
    const details = element("details"); details.append(element("summary", "StockX summary"));
    details.append(element("p", `${report.stockx_summary.sales_count ?? "Unavailable"} sales · ${money(report.stockx_summary.average_sale_price)} average. StockX does not state the period.`));
    root.append(details);
  }
}

export function renderSource(root, payload, openFeedMarket, resolveFeedLink) {
  root.replaceChildren();
  const result = payload.result || payload;
  const source = result.source || payload.source;
  if (source === "the_feed") {
    renderFeedResults(root, result, openFeedMarket, resolveFeedLink);
    return;
  }
  const launch = source === "launch";
  if (launch && result.profitability_available === false) {
    root.append(element("p", "This scan has no verified profitability results. Run a fresh LAUNCH scan when StockX prices are available.", "empty"));
    return;
  }
  const rows = launch ? (result.candidates || []).filter(item => Number(item.profit_cad) > 0)
    : result.items || result.candidates || [];
  if (result.profitability_available === false) root.append(element("p", "Profit not available for these.", "small-note"));
  if (result.ranking_mode && result.profitability_available !== false) {
    root.append(element("p", result.ranking_mode === "budget" ? `Budget ${money(result.budget_cad)} · ${rows.length} of ${result.candidate_count} picked` : "Profitable, by ROI", "small-note"));
    root.append(element("p", `Cost ${money(result.total_checkout_price_cad ?? result.total_listed_price_cad)} · Profit ${money(result.total_profit_cad)}`, "small-note"));
    if (result.excluded_count) root.append(element("p", `${result.excluded_count} excluded because pricing or the exact match was unavailable.`, "small-note"));
  }
  if (result.message) root.append(element("p", result.message, "small-note"));
  if (!rows.length) {
    if (!result.message) root.append(element("p", launch ? "No profitable products found." : "No products found.", "empty"));
    return;
  }
  root.append(sourceList(rows));
}

function feedHeading(tag, label, count) {
  const heading = element(tag, null, "feed-section-heading");
  heading.append(element("span", label), element("span", count, "feed-count"));
  return heading;
}

function renderFeedResults(root, result, openFeedMarket, resolveFeedLink) {
  const content = element("div", null, "feed-results");
  root.append(content);
  const published = typeof result.published_at === "string" ? new Date(result.published_at) : null;
  if (published && Number.isFinite(published.getTime())) {
    const timestamp = element("time", `Saved ${published.toLocaleString("en-CA", {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"})}`);
    timestamp.dateTime = result.published_at;
    const meta = element("div", null, "feed-meta");
    meta.append(timestamp);
    if (result.stale) meta.append(element("span", "Older than 7 days", "feed-stale"));
    content.append(meta);
  } else if (result.stale) {
    content.append(element("p", "Older than 7 days", "feed-stale"));
  }
  const rows = result.items || [];
  if (!rows.length) {
    content.append(element("p", result.message || "No products found.", "empty"));
    return;
  }
  const fresh = rows.filter(item => item.change_type === "new");
  const changed = rows.filter(item => item.change_type === "price_change");
  if (fresh.length) {
    content.append(feedHeading("h3", "New products", fresh.length));
    appendFeedGroups(content, fresh, openFeedMarket, resolveFeedLink);
  }
  if (changed.length) {
    content.append(feedHeading("h3", "Price changes", changed.length), feedList(changed, openFeedMarket));
  }
  if (!fresh.length && !changed.length) {
    content.append(feedHeading("h3", "Full catalogue", rows.length));
    appendFeedGroups(content, rows, openFeedMarket);
    return;
  }
  const details = element("details", null, "feed-full-list");
  details.append(feedHeading("summary", "Full catalogue", rows.length));
  // Build the full catalogue only when opened.
  details.addEventListener("toggle", () => {
    if (details.open && details.children.length === 1) appendFeedGroups(details, rows, openFeedMarket, resolveFeedLink);
  });
  content.append(details);
}

function appendFeedGroups(root, rows, openFeedMarket, resolveFeedLink) {
  const categories = [["apparel", "Apparel"], ["footwear", "Footwear"], ["other", "Other"]];
  const audiences = [["mens", "Men’s / Unisex"], ["womens", "Women’s"], ["kids", "Kids"]];
  for (const [category, categoryLabel] of categories) {
    for (const [audience, audienceLabel] of audiences) {
      const matches = rows.filter(item => (item.category || "other") === category && (item.audience || "mens") === audience);
      if (matches.length) root.append(element("h4", `${categoryLabel} · ${audienceLabel}`, "feed-group"), feedList(matches, openFeedMarket, resolveFeedLink));
    }
  }
}

function brandAction(tag, label, name, src) {
  const control = element(tag, null, "feed-action feed-external");
  control.setAttribute("aria-label", label);
  const logo = element("img", null, `feed-brand-logo feed-brand-${name}`);
  logo.src = src;
  logo.alt = "";
  control.append(logo);
  return control;
}

function feedList(rows, openFeedMarket, resolveFeedLink) {
  const list = element("ul", null, "feed-list");
  const sorted = [...rows].sort((a, b) => (a.name || "").localeCompare(b.name || "", "en-CA", {sensitivity:"base"})
    || (a.url || "").localeCompare(b.url || "", "en-CA"));
  for (const item of sorted) {
    const row = element("li", null, "feed-item");
    const body = element("div", null, "feed-item-body");
    const identity = element("div", null, "feed-identity");
    identity.append(element("strong", item.name || "Unnamed product"));
    const codes = item.style_codes || [];
    if (codes.length) identity.append(element("p", codes.join(", "), "feed-style"));
    const prices = element("div", null, "feed-prices");
    if (item.listed_price_cad != null) {
      if (item.previous_price_cad != null) prices.append(element("span", "Current price ", "visually-hidden"));
      prices.append(element("strong", money(item.listed_price_cad), "feed-current-price"));
    } else {
      prices.append(element("span", "Price unavailable", "feed-price-unavailable"));
    }
    if (item.previous_price_cad != null) {
      const previous = money(item.previous_price_cad);
      const cents = item.listed_price_cad == null ? 0
        : Math.round(Number(item.listed_price_cad) * 100) - Math.round(Number(item.previous_price_cad) * 100);
      const comparison = element("span", null, "feed-old-price");
      if (Number.isSafeInteger(cents) && cents !== 0) {
        const amount = money(Math.abs(cents) / 100);
        const visible = element("span", `${cents > 0 ? "↑" : "↓"} ${amount} · was ${previous}`);
        visible.setAttribute("aria-hidden", "true");
        comparison.append(visible, element("span", `${cents > 0 ? "Up" : "Down"} ${amount} from ${previous}`, "visually-hidden"));
      } else {
        comparison.textContent = `Was ${previous}`;
      }
      prices.append(comparison);
    }
    body.append(identity, prices);
    row.append(body);
    const actions = element("div", null, "feed-actions");
    const href = safeLink(item.url, ["store.example.test"]);
    if (href) {
      const browser = brandAction("a", "Open The FEED", "feed", "/assets/feed.svg");
      browser.href = href; browser.target = "_blank"; browser.rel = "noopener noreferrer";
      actions.append(browser);
    }
    if (openFeedMarket && codes.length) {
      const addMarket = styles => {
        const market = element("button", "Check market", "feed-action feed-market-action");
        market.type = "button";
        market.addEventListener("click", () => openFeedMarket({...item, style_codes: styles}, "market", market));
        actions.append(market);
      };
      if (item.change_type === "new" && resolveFeedLink) {
        const styles = feedStyleCodes(item);
        void Promise.all(styles.map(resolveFeedLink)).then(links => {
          if (row.isConnected === false) return;
          const matched = styles.filter((_, index) => links[index]);
          if (!matched.length) return;
          for (const [index, code] of styles.entries()) {
            if (!links[index]) continue;
            const label = matched.length === 1 ? "Open StockX" : `Open StockX for ${code}`;
            const stockx = brandAction("a", label, "stockx", "/assets/market.svg");
            stockx.href = links[index];
            stockx.rel = "noopener noreferrer";
            if (matched.length > 1) stockx.append(element("span", code));
            actions.append(stockx);
          }
          addMarket(matched);
          if (!actions.parentNode) row.append(actions);
        });
      } else {
        const stockx = brandAction("button", "Open StockX", "stockx", "/assets/market.svg");
        stockx.type = "button";
        stockx.addEventListener("click", () => openFeedMarket(item, "stockx", stockx));
        actions.append(stockx);
        addMarket(codes);
      }
    }
    if (actions.children.length) row.append(actions);
    list.append(row);
  }
  return list;
}

function sourceList(rows) {
  const list = element("ol", null, "history source-list");
  for (const item of rows) {
    const li = element("li"), content = element("div");
    content.append(element("strong", item.name || "Unnamed product"));
    const identity = [item.style_codes?.join(", "), item.size ? `Size ${item.size}` : item.available_sizes?.join(", ")].filter(Boolean).join(" · ");
    if (identity) content.append(element("p", identity, "small-note"));
    if (item.profit_cad != null) {
      const roi = item.roi == null ? null : new Intl.NumberFormat("en-CA", {style:"percent",maximumFractionDigits:2}).format(Number(item.roi));
      content.append(element("p", [`Est. profit ${money(item.profit_cad)}`, `Checkout ${money(item.checkout_price_cad)}`, roi && `ROI ${roi}`].filter(Boolean).join(" · ")));
      if (item.highlight_reason === "highest bid")
        content.append(element("small", `StockX bid ${money(item.market_highest_bid_cad)} · Est. payout ${money(item.seller_payout_cad)}`));
      else if (item.highlight_reason === "avg sale")
        content.append(element("small", `Average sale ${money(item.market_average_cad)} · Est. payout ${money(item.seller_payout_cad)}`));
    } else {
      const price = item.listed_price_cad == null ? "Price unavailable" : money(item.listed_price_cad);
      content.append(element("small", [item.category, price].filter(Boolean).join(" · ")));
    }
    const href = safeLink(item.url, ["store.example.test", "feed.store.example.test"]);
    if (href) { const a = element("a", "View product"); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; content.append(a); }
    li.append(content); list.append(li);
  }
  return list;
}

export function bootResearch({document, send=fetch, delay=setTimeout, newId=() => crypto.randomUUID().replaceAll("-", "")}) {
  const form = document.querySelector("#market-search");
  const marketStatus = document.querySelector("#market-status"), marketResult = document.querySelector("#market-result");
  const sourceStatus = document.querySelector("#source-status"), sourceResult = document.querySelector("#source-result");
  const lookupFeed = async (body, signal) => jsonReply(await send("/api/market-search", {
    method:"POST", credentials:"same-origin", cache:"no-store", signal,
    headers:{"Content-Type":"application/json","X-Scan-Request":"1"}, body:JSON.stringify(body),
  }));
  const openFeedMarket = bootFeedMarket({document, lookup: lookupFeed});
  const budgetForm = document.querySelector("#launch-budget");
  const historyStatus = document.querySelector("#history-status");
  const historyList = document.querySelector("#history-list");
  const historyMore = document.querySelector("#history-more");
  const catalogueCard = document.querySelector("#catalogue-check-card");
  const catalogueForm = document.querySelector("#catalogue-check");
  const catalogueStatus = document.querySelector("#catalogue-check-status");
  const catalogueResult = document.querySelector("#catalogue-check-result");
  const catalogueMore = document.querySelector("#catalogue-check-more");
  const cataloguePrevious = document.querySelector("#catalogue-check-previous");
  let launchJob = null;
  let sourceEpoch = 0;
  let historyEpoch = 0, historySource = null, historyAfter = null;
  let catalogueEpoch = 0;
  if (catalogueCard && catalogueForm && catalogueStatus && catalogueResult) {
    catalogueCard.hidden = true;
    void send("/api/catalogue/check/capability", {credentials:"same-origin",cache:"no-store"}).then(jsonReply)
      .then(data => { catalogueCard.hidden = data.available !== true; })
      .catch(() => { catalogueCard.hidden = true; });
    async function showBulk(requestId, epoch) {
      let after = -1, wantPage = true, loading = false, tick = 0, unavailable = 0, pageIndex = 0;
      const pageStarts = [-1];
      const schedule = ms => {
        const scheduled = ++tick;
        delay(() => { if (scheduled === tick) void poll(); }, ms);
      };
      if (catalogueMore) {
        catalogueMore.hidden = true;
        catalogueMore.onclick = () => {
          if (loading) return;
          pageStarts.splice(pageIndex + 1); pageStarts.push(after); pageIndex++;
          wantPage = true; ++tick; void poll();
        };
      }
      if (cataloguePrevious) {
        cataloguePrevious.hidden = true;
        cataloguePrevious.onclick = () => {
          if (loading || pageIndex === 0) return;
          after = pageStarts[--pageIndex]; wantPage = true; ++tick; void poll();
        };
      }
      async function poll() {
        if (epoch !== catalogueEpoch || loading) return;
        loading = true;
        const shouldRender = wantPage;
        try {
          const result = await jsonReply(await send(`/api/catalogue/bulk/${requestId}?after=${after}`, {credentials:"same-origin",cache:"no-store"}));
          if (epoch !== catalogueEpoch) return;
          if (result.request_id !== requestId || !["pending", "completed", "needs_review"].includes(result.status) || !Array.isArray(result.pages) || result.pages.length > 20) throw new Error("Couldn't read status.");
          if (shouldRender && result.pages.length) {
            catalogueResult.replaceChildren();
            unavailable = 0;
            for (const item of result.pages) {
              after = Math.max(after, item.request.step);
              const page = item.page;
              if (!page) { unavailable++; catalogueResult.append(element("p", "Page unavailable.")); continue; }
              const block = element("div", null, "catalogue-result");
              block.append(element("strong", `${page.row.product || "Unnamed"} · ${page.row.style_code || "No style"}`));
              const checked = Date.parse(item.finished_at);
              block.append(element("p", Number.isNaN(checked) ? "Checked time unavailable" : `Checked ${new Date(checked).toISOString().replace("T", " ").replace("Z", " UTC")}`, "small-note"));
              block.append(element("p", `FEED listed ${money(page.row.listed_price)}`, "small-note"));
              const href = safeLink(page.row.link, ["ca.feed.store.example.test"]);
              if (href) { const a = element("a", "Open FEED product"); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; block.append(a); }
              if (page.reason) block.append(element("p", page.reason));
              if (page.status !== "complete" || page.row.listed_price == null || page.variants.some(v => v.lowest_ask == null)) unavailable++;
              for (const variant of page.variants) {
                block.append(element("p", `Size ${variant.size} · buy ${money(variant.discounted_list_price)} · ask ${money(variant.lowest_ask)} · est. profit ${money(variant.estimated_profit)}`));
                const details = element("details");
                details.append(element("summary", "More prices"));
                details.append(element("p", `Bid ${money(variant.highest_bid)} · Flex ${money(variant.flex_lowest_ask)} · Beat US ${money(variant.beat_us)} · est. payout ${money(variant.estimated_payout)}`));
                block.append(details);
              }
              catalogueResult.append(block);
            }
            wantPage = false;
          }
          if (catalogueMore) catalogueMore.hidden = result.pages_completed <= after + 1;
          if (cataloguePrevious) cataloguePrevious.hidden = pageIndex === 0;
          const state = result.status === "pending" ? "Checking" : result.status === "completed" ? "Done" : "Needs review";
          catalogueStatus.textContent = `${state} · ${result.pages_completed} pages checked${unavailable ? ` · ${unavailable} with unavailable values shown` : ""}.`;
          if (wantPage && !shouldRender && result.pages.length) schedule(0);
          else if (result.status === "pending") schedule(3000);
        } catch (error) { if (epoch === catalogueEpoch) catalogueStatus.textContent = error.message; }
        finally { loading = false; }
      }
      await poll();
    }
    const resume = new URLSearchParams(globalThis.location?.search || "").get("catalogue");
    if (/^[0-9a-f]{32}$/.test(resume || "")) void showBulk(resume, ++catalogueEpoch);
    catalogueForm.addEventListener("submit", async event => {
      event.preventDefault();
      const epoch = ++catalogueEpoch;
      catalogueResult.replaceChildren();
      if (catalogueMore) catalogueMore.hidden = true;
      if (cataloguePrevious) cataloguePrevious.hidden = true;
      const discount = catalogueForm.elements.namedItem("discount_percent").value.trim();
      if (!/^\d{1,2}(?:\.\d{1,2})?$/.test(discount)) {
        catalogueStatus.textContent = "Enter a discount from 0 to 99."; return;
      }
      let requestId;
      try { requestId = newId(); }
      catch { catalogueStatus.textContent = "Reload the app over HTTPS."; return; }
      if (!/^[0-9a-f]{32}$/.test(requestId)) {
        catalogueStatus.textContent = "Reload the app over HTTPS."; return;
      }
      catalogueStatus.textContent = "Sending…";
      try {
        const snapshot = await jsonReply(await send("/api/source-scans/the_feed", {credentials:"same-origin",cache:"no-store"}));
        if (!/^[0-9a-f]{64}$/.test(snapshot.snapshot_id || "")) throw new Error("Load a completed FEED snapshot first.");
        const started = await jsonReply(await send("/api/catalogue/bulk", {method:"POST",credentials:"same-origin",cache:"no-store",
          headers:{"Content-Type":"application/json","X-Scan-Request":"1"},
          body:JSON.stringify({request_id:requestId,snapshot_id:snapshot.snapshot_id,discount_percent:discount})}));
        if (epoch !== catalogueEpoch) return;
        if (started.request_id !== requestId || !["queued", "queue_failed", "submission_unknown"].includes(started.status)) throw new Error("Check failed. Retry.");
        if (started.status !== "queued") {
          catalogueStatus.textContent = "Not sure it was sent. Check Activity first."; return;
        }
        catalogueStatus.textContent = "Queued. Results go to Activity.";
        await showBulk(requestId, epoch);
      } catch (error) { if (epoch === catalogueEpoch) catalogueStatus.textContent = error.message; }
    });
  }
  const feedButton = document.querySelector('[data-source="the_feed"]');
  bootFeedTrigger({document, send, delay, newId, onCompleted: () => feedButton?.click?.()});
  function showCompleted(source, jobId, record) {
    const date = new Date(record.finished_at || record.started_at);
    sourceStatus.textContent = Number.isNaN(date.getTime()) ? "Saved scan" : `Saved ${date.toLocaleString()}`;
    if (source === "launch" && record.result?.profitability_available !== false && Array.isArray(record.result?.candidates)) {
      launchJob = jobId;
      if (budgetForm) budgetForm.hidden = false;
    }
    renderSource(sourceResult, {...record, source});
  }
  async function openSaved(source, jobId) {
    const epoch = ++sourceEpoch;
    launchJob = null;
    if (budgetForm) budgetForm.hidden = true;
    sourceResult.replaceChildren(); sourceStatus.textContent = "Opening saved scan…";
    try {
      const saved = await jsonReply(await send(`/api/source-scans/${source}/${jobId}`, {credentials:"same-origin",cache:"no-store"}));
      if (epoch !== sourceEpoch) return;
      const validId = jobId === "latest" ? /^[0-9a-f]{32}$/.test(saved.id || "") : saved.id === jobId;
      if (!validId || saved.source !== source || !["ready", "unavailable"].includes(saved.status)) throw new Error("Couldn't open this scan.");
      if (saved.status === "ready") showCompleted(source, saved.id, saved);
      else sourceStatus.textContent = saved.message || "Saved scan unavailable.";
    } catch (error) { if (epoch === sourceEpoch) sourceStatus.textContent = error.message; }
  }
  for (const button of document.querySelectorAll("[data-latest-source]")) {
    button.addEventListener("click", () => openSaved(button.dataset.latestSource, "latest"));
  }
  async function loadHistory(source, after="") {
    if (!historyStatus || !historyList || !historyMore) return;
    const epoch = ++historyEpoch;
    historySource = source;
    historyStatus.textContent = "Reading saved scans…";
    try {
      const suffix = after ? `&after=${encodeURIComponent(after)}` : "";
      const data = await jsonReply(await send(`/api/source-scans/${source}?limit=20${suffix}`, {credentials:"same-origin",cache:"no-store"}));
      if (epoch !== historyEpoch) return;
      if (!after) historyList.replaceChildren();
      if (data.durable !== true) {
        historyStatus.textContent = data.message || "Past scans aren't available.";
        historyMore.hidden = true; return;
      }
      if (!Array.isArray(data.jobs) || data.jobs.length > 20 || !(data.next_after === null || /^[1-9]\d{0,18}$/.test(data.next_after))) throw new Error("Saved scan history was invalid.");
      for (const row of data.jobs) {
        if (!row || row.source !== source || !/^[0-9a-f]{32}$/.test(row.id) || !["ready", "unavailable", "running"].includes(row.status)) throw new Error("Saved scan history was invalid.");
        const li = element("li");
        const button = element("button", `${source === "launch" ? "LAUNCH" : "Web Store"} · ${row.status} · ${Number.isNaN(Date.parse(row.started_at)) ? "Time unavailable" : new Date(row.started_at).toLocaleString()}`);
        button.className = "secondary"; button.type = "button";
        button.addEventListener("click", () => openSaved(source, row.id));
        li.append(button); historyList.append(li);
      }
      historyAfter = data.next_after;
      historyMore.hidden = !historyAfter;
      historyStatus.textContent = data.jobs.length ? "" : "No past scans.";
    } catch (error) { if (epoch === historyEpoch) historyStatus.textContent = error.message; }
  }
  document.querySelector("#history-launch")?.addEventListener("click", () => loadHistory("launch"));
  document.querySelector("#history-brand")?.addEventListener("click", () => loadHistory("brand_catalogue"));
  historyMore?.addEventListener("click", () => historySource && historyAfter ? loadHistory(historySource, historyAfter) : undefined);
  budgetForm?.addEventListener("submit", async event => {
    event.preventDefault();
    if (!launchJob) return;
    const jobId = launchJob, epoch = ++sourceEpoch;
    const budget = budgetForm.elements.namedItem("budget_cad").value.trim() || null;
    sourceStatus.textContent = "Ranking…";
    try {
      const data = await jsonReply(await send(`/api/source-scans/launch/${jobId}/ranking`, {method:"POST",credentials:"same-origin",cache:"no-store",headers:{"Content-Type":"application/json","X-Scan-Request":"1"},body:JSON.stringify({budget_cad:budget})}));
      if (epoch !== sourceEpoch) return;
      sourceStatus.textContent = data.status === "ready" ? "" : data.message;
      renderSource(sourceResult, data);
    } catch (error) { if (epoch === sourceEpoch) sourceStatus.textContent = error.message; }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault(); marketResult.replaceChildren(); marketStatus.textContent = "Checking StockX…";
    const identifier = form.elements.namedItem("identifier").value.trim();
    const size = form.elements.namedItem("size").value.trim() || null;
    try {
      const data = await jsonReply(await send("/api/market-search", {method:"POST", credentials:"same-origin", cache:"no-store", headers:{"Content-Type":"application/json","X-Scan-Request":"1"}, body:JSON.stringify({identifier,size})}));
      marketStatus.textContent = data.status === "matched" ? "Exact product match" : data.message;
      renderMarket(marketResult, data);
    } catch (error) { marketStatus.textContent = error.message; }
  });
  for (const button of document.querySelectorAll("[data-source]")) button.addEventListener("click", async () => {
    const source = button.dataset.source, epoch = ++sourceEpoch;
    launchJob = null;
    if (budgetForm) budgetForm.hidden = true;
    sourceStatus.textContent = source === "the_feed" ? "Loading…" : `Starting ${source === "launch" ? "LAUNCH" : "Web Store"} scan…`;
    try {
      if (source === "the_feed") {
        sourceResult.replaceChildren();
        const data = await jsonReply(await send("/api/source-scans/the_feed", {credentials:"same-origin",cache:"no-store"}));
        if (epoch !== sourceEpoch) return;
        const hasResults = data.status === "ready" || data.status === "stale";
        sourceStatus.textContent = hasResults ? "" : data.message;
        if (hasResults) {
          const links = new Map();
          // Check each new style once per view and keep catalogue reads sequential.
          let previous = Promise.resolve();
          const resolveFeedLink = code => {
            if (!links.has(code)) {
              previous = previous.then(async () => {
                if (epoch !== sourceEpoch) return null;
                try {
                  const data = await lookupFeed({identifier: code, size: null, view: "product"});
                  return data.status === "matched" && data.product?.product_id
                    ? stockxProductUrl(data.product.stockx_url) : null;
                } catch {
                  return null;
                }
              });
              links.set(code, previous);
            }
            return links.get(code);
          };
          renderSource(sourceResult, data, openFeedMarket, resolveFeedLink);
        }
        return;
      }
      const category = source === "brand_catalogue" ? document.querySelector("#brand-category").value || null : null;
      const job = await jsonReply(await send(`/api/source-scans/${source}`, {method:"POST",credentials:"same-origin",cache:"no-store",headers:{"Content-Type":"application/json","X-Scan-Request":"1"},body:JSON.stringify({category})}));
      async function poll() {
        if (epoch !== sourceEpoch) return;
        const result = await jsonReply(await send(`/api/source-scans/${source}/${job.id}`, {credentials:"same-origin",cache:"no-store"}));
        if (epoch !== sourceEpoch) return;
        if (result.status === "running") {
          sourceStatus.textContent = "Scanning… (a few minutes)";
          delay(() => { void poll().catch(error => { if (epoch === sourceEpoch) sourceStatus.textContent = error.message; }); }, 3000);
          return;
        }
        if (result.status === "ready") showCompleted(source, job.id, result);
        else sourceStatus.textContent = result.message;
      }
      await poll();
    } catch (error) { if (epoch === sourceEpoch) sourceStatus.textContent = error.message; }
  });
}

if (typeof document !== "undefined" && document.querySelector("#market-search")) bootResearch({document});
