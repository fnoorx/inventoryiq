const MAX_PHOTO_BYTES = 4 * 1024 * 1024;
const PHOTO_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);

async function jsonReply(response) {
  if (response.status === 401) throw new Error("Signed out. Reload and sign in.");
  if (!(response.headers.get("Content-Type") || "").toLowerCase().includes("application/json")) {
    throw new Error("Receipt reader failed.");
  }
  let body;
  try { body = await response.json(); } catch { throw new Error("Receipt reader failed."); }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Error("Receipt reader failed.");
  if (!response.ok) throw new Error(typeof body.error === "string" ? body.error : "Receipt reader unavailable.");
  return body;
}

export function receiptSummary(proposal) {
  if (!proposal || typeof proposal !== "object" || !Array.isArray(proposal.lines) || proposal.requires_review !== true) {
    throw new Error("Couldn't read the receipt. Enter it manually.");
  }
  const display = value => typeof value === "string" && value.trim() ? value.trim() : "unreadable";
  const money = value => typeof value === "string" && /^[0-9]+\.[0-9]{2}$/.test(value)
    ? proposal.currency === "CAD" ? `CAD ${value}` : `${value} (currency unverified)` : "unreadable";
  const rows = [
    `Store: ${display(proposal.retailer)}`,
    `Date: ${display(proposal.purchase_date)}`,
    `Reference: ${display(proposal.receipt_reference)}`,
    `Currency: ${display(proposal.currency)}`,
    `Subtotal: ${money(proposal.subtotal)} · Tax: ${money(proposal.tax)}`,
    `Shipping: ${money(proposal.shipping)} · Discount: ${money(proposal.discount)} · Receipt total: ${money(proposal.total)}`,
  ];
  for (const [index, line] of proposal.lines.entries()) {
    if (!line || typeof line !== "object") throw new Error("Couldn't read the receipt. Enter it manually.");
    rows.push(`Line ${index + 1}: ${display(line.description)} · ${display(line.style_code)} · size ${display(line.size)} · quantity ${Number.isInteger(line.quantity) ? line.quantity : "unreadable"} · printed total ${money(line.printed_line_total)}`);
  }
  if (!proposal.lines.length) rows.push("No items found. Enter them manually.");
  for (const warning of proposal.warnings || []) if (typeof warning === "string") rows.push(`Check: ${warning}`);
  return rows;
}

export function bootReceipt({ document, fetch: send }) {
  const $ = selector => document.querySelector(selector);
  const form = $("#receipt-form"), photo = $("#receipt-photo"), status = $("#receipt-status");
  let busy = false, generation = 0;
  const say = (message, error = false) => {
    status.textContent = message;
    status.classList.toggle("error", error);
  };
  const clear = () => { $("#receipt-result").hidden = true; $("#receipt-summary").replaceChildren(); };
  const ready = (async () => {
    try {
      const response = await send("/api/receipt/config", { credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" } });
      const config = await jsonReply(response);
      if (config.available !== true) { say("Receipt photos are off. Enter details manually."); return; }
      form.hidden = false;
      say("");
    } catch (error) { say(error.message, true); }
  })();
  photo.addEventListener("change", () => { generation++; clear(); });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy) return;
    const file = photo.files?.[0];
    if (!file || !PHOTO_TYPES.has(file.type) || !file.size || file.size > MAX_PHOTO_BYTES) {
      say("Choose one photo, up to 4 MB.", true); return;
    }
    const current = ++generation;
    busy = true; $("#receipt-submit").disabled = true; clear();
    say("Reading the receipt…");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 60_000);
    try {
      const response = await send("/api/receipt/propose", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": file.type, "X-Scan-Request": "1" },
        body: file, signal: controller.signal,
      });
      const result = await jsonReply(response);
      if (current !== generation) return;
      const rows = receiptSummary(result.proposal);
      for (const row of rows) { const p = document.createElement("p"); p.textContent = row; $("#receipt-summary").append(p); }
      $("#receipt-result").hidden = false;
      say("Check each field against the receipt.");
    } catch (error) {
      if (current === generation) say(error.name === "AbortError" ? "Timed out. Retry or enter manually." : error.message, true);
    } finally {
      clearTimeout(timer); if (current === generation) photo.value = ""; busy = false; $("#receipt-submit").disabled = false;
    }
  });
  return { ready };
}

if (typeof document !== "undefined" && document.querySelector("#receipt-form")) {
  bootReceipt({ document, fetch });
}
