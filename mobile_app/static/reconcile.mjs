const ISSUE_LABELS = {
  blocked: "Units with invalid costs or floor override", blank_text_cells: "Blank cells retained",
  unreadable_cells: "Unreadable cells", pending_skipped: "Units with pending Sheet fields",
  missing_ids: "Rows missing an inventory ID", malformed_ids: "Rows with invalid IDs",
  duplicate_ids: "Duplicate IDs", unknown_ids: "IDs absent from test inventory",
  missing_from_sheet: "Test units absent from the copied Sheet", missing_cost_units: "Units missing a positive cost",
  different_shoe: "IDs on a different shoe", identity_held: "Units still on identity hold",
  conflicts: "Conflicts", floor_override_column_missing: "Floor Override column missing",
};
const FIELDS = new Set(["status", "style_code", "product_name", "size", "location", "item_type",
  "purchase_date", "sale_date", "platform", "payout", "price_paid", "total_cost", "floor_override",
  "identity_hold", "repricer_blocked", "repricer_block_reason"]);
const count = value => Number.isSafeInteger(value) && value >= 0;
const TEXT_FIELDS = new Set(["status", "style_code", "product_name", "size", "location", "item_type", "platform"]);
const safeValue = (value, field) => value === null || typeof value === "boolean" ||
  TEXT_FIELDS.has(field) && typeof value === "string" && value.length <= 200 && !/[\x00-\x1f\x7f]/.test(value) ||
  typeof value === "string" && value.length <= 40 &&
  (/^-?\d{1,12}\.\d{2}$/.test(value) || /^\d{4}-\d{2}-\d{2}$/.test(value) ||
   ["Unavailable", "Present"].includes(value));

export async function readReconcileResponse(response) {
  if (response.status === 401 || response.redirected) throw new Error("Signed out. Sign in again.");
  if (!response.ok) throw new Error("Unavailable.");
  if (!response.headers.get("content-type")?.includes("application/json")) throw new Error("Invalid reconcile preview reply.");
  const data = await response.json();
  if (!data || data.read_only !== true || data.scope !== "isolated_test" || data.source !== "copied_snapshots" ||
      typeof data.needs_review !== "boolean" || typeof data.truncated !== "boolean" ||
      !count(data.changed_units) || !count(data.change_count) || !count(data.holds_cleared) || !count(data.unblocked_units) ||
      !data.issue_counts || Object.keys(data.issue_counts).length !== Object.keys(ISSUE_LABELS).length ||
      Object.keys(ISSUE_LABELS).some(key => !count(data.issue_counts[key])) ||
      !Array.isArray(data.changes) || data.changes.length > 200 || data.changes.some(change =>
        !change || !/^INV-(?:[0-9]{6}|[1-9][0-9]{6,})$/.test(change.inventory_id) || /^INV-0+$/.test(change.inventory_id) ||
        change.inventory_id.length > 100 || !FIELDS.has(change.field) || !safeValue(change.old_value, change.field) || !safeValue(change.new_value, change.field))) {
    throw new Error("Invalid reconcile preview reply.");
  }
  return data;
}

export function bootReconcile({ document, fetch: send }) {
  const $ = selector => document.querySelector(selector);
  const button = $("#reconcile-refresh"), status = $("#reconcile-status");
  let version = 0;
  async function refresh() {
    const current = ++version;
    button.disabled = true;
    status.textContent = "Comparing…";
    $("#reconcile-issues").replaceChildren();
    $("#reconcile-changes").replaceChildren();
    try {
      const data = await readReconcileResponse(await send("/api/operations/reconcile-preview", {
        method: "GET", credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" },
      }));
      if (current !== version) return;
      status.textContent = `${data.changed_units} test units · ${data.change_count} proposed field changes. ${data.needs_review ? "Proposals or uncertain cases need review." : "No uncertainty reported."} ${data.truncated ? "Only the first 200 changes are shown." : ""} No records changed.`;
      for (const [key, label] of Object.entries(ISSUE_LABELS)) {
        if (!data.issue_counts[key]) continue;
        const item = document.createElement("li");
        item.textContent = `${label}: ${data.issue_counts[key]}`;
        $("#reconcile-issues").append(item);
      }
      for (const change of data.changes) {
        const item = document.createElement("li"), title = document.createElement("strong"), detail = document.createElement("p");
        title.textContent = `${change.inventory_id} · ${change.field.replaceAll("_", " ")}`;
        const shown = value => value === null ? "Missing / empty" : String(value);
        detail.textContent = `Before: ${shown(change.old_value)} → After: ${shown(change.new_value)}`;
        item.append(title, detail);
        $("#reconcile-changes").append(item);
      }
    } catch {
      if (current === version) status.textContent = "Unavailable. Nothing changed.";
    } finally {
      if (current === version) button.disabled = false;
    }
  }
  button.addEventListener("click", () => { void refresh(); });
  return { refresh };
}

if (typeof document !== "undefined" && document.querySelector("#reconcile-refresh")) bootReconcile({ document, fetch });
