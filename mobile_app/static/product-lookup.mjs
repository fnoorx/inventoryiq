// Catalog evidence belongs to one barcode, never to a camera frame or row index.
import { imageUrl } from "./seller-market.mjs";
const idPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const field = (value, limit = 240) => typeof value === "string" ? value.trim().slice(0, limit) : "";

export function normalizeProduct(value, gtin) {
  if (!value || typeof value.gtin !== "string" || value.gtin.padStart(14, "0") !== gtin.padStart(14, "0")) return null;
  const product = {};
  for (const key of ["gtin", "product_id", "variant_id", "title", "brand", "style_code", "variant_value", "size", "size_system"]) product[key] = field(value[key]);
  if (field(value.product_type)) product.product_type = field(value.product_type);
  const image = imageUrl(value.image_url);
  if (image) product.image_url = image;
  if (!idPattern.test(product.product_id) || !idPattern.test(product.variant_id) || !product.title || !product.style_code || !product.variant_value) return null;
  product.gtin = gtin;
  product.stockx_url = "";
  try {
    const url = new URL(value.stockx_url);
    if (url.protocol === "https:" && url.hostname === "stockx.com" && !url.username && !url.password && !url.port) product.stockx_url = url.href;
  } catch {}
  for (const key of ["is_flex_eligible", "is_direct_eligible"]) product[key] = typeof value[key] === "boolean" ? value[key] : null;
  product.warnings = Array.isArray(value.warnings) ? value.warnings.filter(item => typeof item === "string").slice(0, 8).map(item => field(item)) : [];
  return product;
}

export async function readProductResponse(response, gtin) {
  const type = (response.headers.get("Content-Type") || "").toLowerCase();
  if (response.redirected || !type.includes("application/json")) throw new Error("Lookup failed. Reload and retry.");
  let data;
  try { data = JSON.parse(await response.text()); }
  catch { throw new Error("Lookup failed. Retry."); }
  if (!response.ok) {
    const error = new Error(typeof data?.error === "string" ? data.error : "Lookup unavailable. Retry.");
    error.signInRequired = response.status === 401 && data?.sign_in_required === true;
    throw error;
  }
  if (!data || typeof data.gtin !== "string" || data.gtin.padStart(14, "0") !== gtin.padStart(14, "0")) throw new Error("Lookup didn't match this barcode.");
  if (data.status === "not_found" || data.status === "incomplete") return { state: data.status, message: field(data.message), product: null };
  const product = data.status === "matched" ? normalizeProduct(data.product, gtin) : null;
  if (!product) throw new Error("Incomplete product details. Not matched.");
  return { state: "matched", product, message: "Check it matches the box." };
}

export class ProductLookups {
  constructor(changed) { this.changed = changed; this.records = new Map(); this.controllers = new Set(); this.epoch = 0; }
  reset() {
    this.epoch++;
    this.controllers.forEach(controller => controller.abort());
    this.controllers.clear(); this.records.clear();
  }
  async lookup(code) {
    if (["loading", "matched", "not_found", "incomplete"].includes(this.records.get(code.key)?.state)) return;
    const epoch = this.epoch;
    const controller = new AbortController(); this.controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 40000);
    this.records.set(code.key, { state: "loading", message: "Looking up…" }); this.changed();
    try {
      const response = await fetch("/api/lookup", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Scan-Request": "1" },
        body: JSON.stringify({ gtin: code.gtin }), credentials: "same-origin", cache: "no-store", signal: controller.signal,
      });
      const record = await readProductResponse(response, code.gtin);
      if (epoch === this.epoch) this.records.set(code.key, record);
    } catch (error) {
      if (epoch === this.epoch) this.records.set(code.key, { state: "error", message: error.name === "AbortError" ? "Lookup timed out. Retry." : error.message, signInRequired: error.signInRequired });
    } finally {
      clearTimeout(timeout); this.controllers.delete(controller);
      if (epoch === this.epoch) this.changed();
    }
  }
}
