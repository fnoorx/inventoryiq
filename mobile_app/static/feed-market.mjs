import { appendLiveMarket, appendSellerSales, imageUrl } from "./seller-market.mjs";

export function stockxProductUrl(value) {
  try {
    const url = new URL(value);
    if (url.origin === "https://stockx.com" && !url.username && !url.password
        && /^\/[a-z0-9][a-z0-9-]{1,200}$/.test(url.pathname) && !url.search && !url.hash) return url.href;
  } catch { /* The catalogue did not return a product link. */ }
  return null;
}

export function feedStyleCodes(item) {
  return [...new Set((item.style_codes || []).map(code => code.trim().toUpperCase()).filter(Boolean))];
}

export function bootFeedMarket({document, lookup}) {
  const dialog = document.querySelector("#feed-market-dialog");
  if (!dialog) return null;
  const title = dialog.querySelector("h2");
  const stylePicker = dialog.querySelector("#feed-market-style");
  const sizePicker = dialog.querySelector("#feed-market-size");
  const status = dialog.querySelector(".status");
  const result = dialog.querySelector(".feed-market-result");
  const link = dialog.querySelector(".feed-stockx-link");
  const close = dialog.querySelector(".feed-market-close");
  let mode, controller, product, opener, itemTitle;
  let revision = 0;

  function node(tag, content) {
    const element = document.createElement(tag);
    if (content != null) element.textContent = content;
    return element;
  }

  function cancelLookup() {
    controller?.abort();
    controller = new AbortController();
    return ++revision;
  }

  function reset() {
    stylePicker.parentElement.hidden = true;
    sizePicker.parentElement.hidden = true;
    link.hidden = true;
    link.removeAttribute("href");
    result.replaceChildren();
    product = null;
  }

  async function loadMarket() {
    const expected = product;
    const size = sizePicker.value || null;
    const selected = sizePicker.selectedOptions[0];
    const current = cancelLookup();
    result.replaceChildren();
    status.textContent = size ? `Checking size ${size}…` : "Checking all sizes…";
    try {
      const data = await lookup({identifier: stylePicker.value, size}, controller.signal);
      if (current !== revision) return;
      if (data.status !== "matched" || data.product?.product_id !== expected.product_id
          || (size && data.product?.variant_id !== selected?.dataset.variantId)) {
        throw new Error(data.message || "StockX data didn’t match this product.");
      }
      status.textContent = "";
      const src = imageUrl(data.market?.image_url);
      if (src) {
        const picture = node("img");
        picture.className = "shoe-image";
        picture.alt = expected.title;
        picture.referrerPolicy = "no-referrer";
        picture.crossOrigin = "anonymous";
        picture.src = src;
        result.append(picture);
      }
      const card = node("section");
      card.className = "seller-market";
      if (size) {
        const prices = data.live_prices;
        appendLiveMarket(card, prices?.currency === "CAD"
          ? {state: "ready", prices} : {state: "error"});
      }
      card.append(node("strong", "Recent sales · CAD"));
      appendSellerSales(card, {state: "ready", report: data.market}, loadMarket);
      result.append(card);
    } catch (error) {
      if (current !== revision) return;
      status.textContent = error.message;
      showRetry(loadMarket);
    }
  }

  function showRetry(action) {
    const retry = node("button", "Retry");
    retry.type = "button";
    retry.className = "secondary";
    retry.addEventListener("click", action);
    result.append(retry);
  }

  async function loadProduct() {
    sizePicker.parentElement.hidden = true;
    link.hidden = true;
    product = null;
    result.replaceChildren();
    status.textContent = "Finding the exact StockX product…";
    title.textContent = itemTitle;
    const current = cancelLookup();
    try {
      const view = mode === "stockx" ? "product" : "catalog";
      const data = await lookup({identifier: stylePicker.value, size: null, view}, controller.signal);
      if (current !== revision) return;
      if (data.status !== "matched" || !data.product?.product_id) {
        status.textContent = data.message || "No exact StockX match for this style.";
        return;
      }
      product = data.product;
      title.textContent = product.title || itemTitle;
      const href = stockxProductUrl(product.stockx_url);
      if (href) {
        link.href = href;
        link.hidden = false;
      }
      if (mode === "stockx") {
        status.textContent = href ? "" : "StockX did not provide a link for this product.";
        return;
      }
      sizePicker.replaceChildren(node("option", "All sizes"));
      sizePicker.options[0].value = "";
      for (const variant of data.sizes || []) {
        const option = node("option", variant.size);
        option.value = variant.size;
        option.dataset.variantId = variant.variant_id;
        sizePicker.append(option);
      }
      sizePicker.value = "";
      sizePicker.parentElement.hidden = sizePicker.options.length < 2;
      await loadMarket();
      if (!data.sizes && product === data.product) {
        const note = node("p", "StockX sizes are temporarily unavailable.");
        note.className = "small-note";
        result.prepend(note);
      }
    } catch (error) {
      if (current !== revision) return;
      status.textContent = error.message;
      showRetry(loadProduct);
    }
  }

  sizePicker.addEventListener("change", loadMarket);
  stylePicker.addEventListener("change", loadProduct);
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    cancelLookup();
    opener?.focus({preventScroll: true});
  });

  return function open(item, action, button) {
    mode = action;
    opener = button;
    reset();
    itemTitle = item.name || "FEED product";
    title.textContent = itemTitle;
    status.textContent = "";
    const codes = feedStyleCodes(item);
    stylePicker.replaceChildren(...codes.map(code => {
      const option = node("option", code);
      option.value = code;
      return option;
    }));
    stylePicker.parentElement.hidden = codes.length < 2;
    dialog.showModal();
    if (codes.length === 1) return loadProduct();
    if (codes.length > 1) {
      const prompt = node("option", "Choose a style");
      prompt.value = "";
      prompt.disabled = true;
      stylePicker.prepend(prompt);
      stylePicker.value = "";
      status.textContent = "Choose the style you want to check.";
    } else {
      status.textContent = "This item has no saved style code.";
    }
  };
}
