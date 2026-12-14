import test from "node:test";
import assert from "node:assert/strict";
import { calculatedCost, suggestedTax } from "../static/purchase-tax.mjs";

test("adult and explicit youth sizes remain distinct, with 6Y/6.5Y boundary", () => {
  const rate = (size, size_system = "") => suggestedTax({ item_type: "Footwear", size, size_system, product_name: "Brand shoe" }).rate;
  assert.equal(rate("6Y"), 5); assert.equal(rate("6.5Y"), 13); assert.equal(rate("7Y"), 13);
  assert.equal(rate("6"), 13); assert.equal(rate("6", "US youth"), 5);
  assert.equal(rate("6", "us m"), 13); assert.equal(rate("6W"), 13);
  assert.equal(rate("13C"), 5);
  assert.equal(suggestedTax({ item_type: "Footwear", size: "6", size_system: "us m", product_name: "Brand ModelA (GS)" }).rate, 5);
  assert.equal(suggestedTax({ item_type: "Footwear", size: "38", size_system: "EU", product_name: "Brand ModelA (GS)" }).rate, 13);
});

test("children apparel and excluded sports items use separate defaults", () => {
  assert.equal(suggestedTax({ item_type: "Apparel", size: "L", product_name: "Brand kids hoodie" }).rate, 5);
  assert.equal(suggestedTax({ item_type: "Apparel", size: "YM", product_name: "Brand hoodie" }).rate, 5);
  assert.equal(suggestedTax({ item_type: "Apparel", size: "L", product_name: "Brand hoodie" }).rate, 13);
  assert.equal(suggestedTax({ item_type: "Footwear", size: "5Y", product_name: "Brand soccer cleats" }).rate, 13);
  assert.equal(suggestedTax({ item_type: "Footwear", size: "5Y", product_name: "Junior firm ground boots" }).rate, 13);
});

test("preview money uses exact cents and half-up rounding with no missing-price zero", () => {
  assert.deepEqual(calculatedCost("69.98", 5), { tax: "3.50", total: "73.48" });
  assert.deepEqual(calculatedCost("0.10", 5), { tax: "0.01", total: "0.11" });
  assert.deepEqual(calculatedCost("100.00", 13), { tax: "13.00", total: "113.00" });
  for (const value of ["", "0", "NaN", "-1", "$100", "1.234"]) assert.equal(calculatedCost(value, 5), null);
});
