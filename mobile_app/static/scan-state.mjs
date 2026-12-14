// Pure scan state: one explicit acceptance per pair, independent of camera frames.
import { normalizeProduct } from "./product-lookup.mjs";
export const STORAGE_KEY = "inventoryiq-phone-prototype-v1";
export const LIMIT = 100;

export function validGtin(value) {
  if (typeof value !== "string" || !/^(?:\d{8}|\d{12,14})$/.test(value)) return false;
  const digits = [...value].map(Number);
  const check = digits.pop();
  const sum = digits.reverse().reduce((total, digit, index) => total + digit * (index % 2 ? 1 : 3), 0);
  return (10 - sum % 10) % 10 === check;
}

export function normalizeCode(code) {
  if (!code || !validGtin(code.gtin)) return null;
  return {
    gtin: code.gtin,
    format: ["UPCA", "UPCE", "EAN8", "EAN13", "MANUAL"].includes(code.format) ? code.format : "MANUAL",
    key: code.gtin.padStart(14, "0"),
  };
}

export function restoreHistory(raw) {
  try {
    const data = JSON.parse(raw);
    if (data?.version !== 1 || !Array.isArray(data.scans)) return [];
    const seen = new Set();
    return data.scans.filter(scan => {
      if (!normalizeCode(scan) || typeof scan.id !== "string" || !/^TEST-[a-zA-Z0-9-]{1,80}$/.test(scan.id)
        || !Number.isFinite(Date.parse(scan.acceptedAt)) || seen.has(scan.id)) return false;
      seen.add(scan.id);
      return true;
    }).slice(-LIMIT).map(scan => {
      const restored = { ...normalizeCode(scan), id: scan.id, acceptedAt: scan.acceptedAt };
      const product = normalizeProduct(scan.product, scan.gtin);
      if (product) restored.product = product;
      return restored;
    });
  } catch { return []; }
}

export class ScanSession {
  constructor(scans = []) {
    this.scans = scans;
    this.candidates = [];
    this.phase = "ready";
  }

  detect(codes) {
    if (this.phase !== "ready") return false;
    const unique = new Map();
    for (const input of codes) {
      const code = normalizeCode(input);
      if (code) unique.set(code.key, code);
    }
    if (!unique.size) return false;
    this.candidates = [...unique.values()];
    this.phase = "review";
    return true;
  }

  accept(key, id, acceptedAt, product = null) {
    if (this.phase !== "review" || this.scans.length >= LIMIT) return null;
    const code = this.candidates.find(candidate => candidate.key === key);
    if (!code) return null;
    const scan = { ...code, id, acceptedAt };
    const matchedProduct = normalizeProduct(product, code.gtin);
    if (matchedProduct) scan.product = matchedProduct;
    this.scans.push(scan);
    this.candidates = [];
    this.phase = "accepted";
    return scan;
  }

  nextPair() {
    this.candidates = [];
    this.phase = "ready";
  }

  serialize() {
    return JSON.stringify({ version: 1, scans: this.scans });
  }
}
