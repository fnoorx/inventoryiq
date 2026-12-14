// Integer-cent previews mirror the server's Decimal/ROUND_HALF_UP calculation.
const CHILD = /\b(?:kids?|children(?:'s)?|youth|boys?|girls?|infants?|toddlers?|junior|gs|ps|td)\b/i;
const SPECIALIST = /\b(?:cleats?|soccer|skates?|inline|ski|bowling|flippers?|wetsuits?|costumes?|football boots?|firm ground|artificial grass|fg|ag|sg|mg)\b/i;

export function suggestedTax({ item_type = "", size = "", size_system = "", product_name = "" }) {
  size = size.trim().toUpperCase(); size_system = size_system.trim().toUpperCase();
  if (SPECIALIST.test(product_name)) return { rate: 13, reason: "Sports/costume item: 13% (check receipt)." };
  if (item_type === "Footwear") {
    let youth = /^([0-9]+(?:\.[05])?)\s*Y$/.exec(size);
    const child = /^([0-9]+(?:\.[05])?)\s*C$/.exec(size);
    const childTitle = /\((?:GS|PS|TD|KIDS|YOUTH|BOYS|GIRLS)\)|\b(?:GRADE SCHOOL|BIG KIDS)\b/i.test(product_name);
    const explicitYouth = ["US Y", "US YOUTH", "US GS", "US KIDS", "US CHILDREN"].includes(size_system)
      || (childTitle && ["", "US", "US M", "US MEN"].includes(size_system));
    if (!youth && explicitYouth) youth = /^([0-9]+(?:\.[05])?)$/.exec(size);
    if (youth && Number(youth[1]) > 0 && Number(youth[1]) <= 6) return { rate: 5, reason: "Youth shoe (to 6Y): 5% GST." };
    if (child && Number(child[1]) > 0 && Number(child[1]) <= 13.5) return { rate: 5, reason: "Kids' shoe: 5% GST." };
  }
  if (item_type === "Apparel" && (CHILD.test(product_name) || CHILD.test(size_system) || /^(?:[0-9]+(?:-[0-9]+)?\s*[MT]|[0-9]+\s*Y|Y(?:XS|S|M|L|XL|XXL))$/.test(size))) {
    return { rate: 5, reason: "Kids' clothing: 5% GST (check receipt)." };
  }
  return { rate: 13, reason: "13% HST." };
}

export function calculatedCost(price, rate) {
  if (!/^[0-9]{1,7}(?:\.[0-9]{1,2})?$/.test(price) || ![5, 13].includes(rate)) return null;
  const [whole, fraction = ""] = price.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  if (cents <= 0n) return null;
  const tax = (cents * BigInt(rate) + 50n) / 100n;
  const money = value => `${value / 100n}.${String(value % 100n).padStart(2, "0")}`;
  return { tax: money(tax), total: money(cents + tax) };
}
