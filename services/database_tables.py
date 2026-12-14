from sqlalchemy import (
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    false,
)

metadata = MetaData()

inventory_id_sequence = Table(
    "inventory_id_sequence",
    metadata,
    Column("sequence_number", Integer, primary_key=True, autoincrement=True),
    Column("allocated_at", Text, nullable=False),
    sqlite_autoincrement=True,
)

inventory_units = Table(
    "inventory_units",
    metadata,
    Column("inventory_id", Text, primary_key=True),
    Column("location", Text, nullable=False),
    Column("purchase_date", Text, nullable=False),
    Column("item_type", Text, nullable=False),
    Column("style_code", Text, nullable=False),
    Column("product_name", Text, nullable=False),
    Column("size", Text, nullable=False),
    Column("price_paid", Float, nullable=False),
    Column("total_cost", Float, nullable=False),
    Column("status", Text, nullable=False),
    Column("source_identifier", Text, nullable=False, server_default=""),
    Column("stockx_product_id", Text, nullable=False, server_default=""),
    Column("stockx_variant_id", Text, nullable=False, server_default=""),
    Column("sheet_row", Integer),
    Column("sheet_sync_status", Text, nullable=False),
    Column("sheet_sync_error", Text),
    Column("source_message_id", Text, unique=True),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("sheet_synced_at", Text),
    # Money columns added from here on use exact decimals, never floats.
    Column("floor_override", Numeric(12, 2)),
    Column("repricer_blocked", Boolean, nullable=False, server_default=false()),
    Column("repricer_block_reason", Text),
    # StockX links: the sale's order (history and sold-item sync) and the listing.
    Column("order_number", Text),
    Column("stockx_listing_id", Text),
    # The sale, recorded in the database first; the Sheet is written after it.
    Column("sale_date", Text),
    Column("payout", Numeric(12, 2)),
    Column("platform", Text),
    # Comma-separated fields the bot changed that the Sheet has not received yet.
    Column("sheet_pending_fields", Text),
    # Why this unit's ID is on hold (it sits on another shoe's Sheet row); while
    # set, nothing reads that row into the unit or writes the unit into it.
    Column("identity_hold", Text),
    Column("receipt_reference", Text, nullable=False, server_default=""),
    # App intake's exactly-once key (UUID4 hex); the fingerprint detects a reused key.
    Column("app_request_id", Text),
    Column("app_request_fingerprint", Text),
)

Index(
    "inventory_units_sheet_sync_status_idx",
    inventory_units.c.sheet_sync_status,
)
Index(
    "inventory_units_sheet_row_idx",
    inventory_units.c.sheet_row,
)
Index(
    "inventory_units_order_number_idx",
    inventory_units.c.order_number,
    unique=True,
)
Index(
    "inventory_units_stockx_listing_id_idx",
    inventory_units.c.stockx_listing_id,
    unique=True,
)
Index("inventory_units_app_request_id_idx", inventory_units.c.app_request_id, unique=True)

label_scans = Table(
    "label_scans",
    metadata,
    Column("scan_id", Text, primary_key=True),
    Column("source_message_id", Text, nullable=False, unique=True),
    Column("source_attachment_id", Text, nullable=False),
    Column("image_sha256", Text, nullable=False, unique=True),
    Column("state", Text, nullable=False),
    Column("barcode_results_json", Text, nullable=False, server_default="[]"),
    Column("raw_vision_json", Text),
    Column("normalized_extraction_json", Text),
    Column("market_data_json", Text),
    Column("stockx_product_id", Text, nullable=False, server_default=""),
    Column("stockx_variant_id", Text, nullable=False, server_default=""),
    Column("validation_status", Text, nullable=False, server_default="received"),
    Column("warning_details_json", Text, nullable=False, server_default="[]"),
    Column("error_details", Text),
    Column("supplied_price", Float),
    Column("location", Text, nullable=False),
    Column("purchase_date", Text, nullable=False),
    Column("linked_inventory_id", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("confirmed_at", Text),
)

Index(
    "label_scans_message_attachment_idx",
    label_scans.c.source_message_id,
    label_scans.c.source_attachment_id,
    unique=True,
)
Index("label_scans_state_idx", label_scans.c.state)

processed_stockx_orders = Table(
    "processed_stockx_orders",
    metadata,
    Column("order_number", Text, primary_key=True),
)

# One row per field changed by reconcile (and later, other writers).
inventory_audit = Table(
    "inventory_audit",
    metadata,
    Column("audit_id", Text, primary_key=True),
    Column(
        "inventory_id",
        Text,
        ForeignKey("inventory_units.inventory_id"),
        nullable=False,
    ),
    Column("field", Text, nullable=False),
    Column("old_value", Text),
    Column("new_value", Text),
    Column("source", Text, nullable=False),
    Column("changed_at", Text, nullable=False),
)

# Phone intake keeps exact reviewed amounts and source metadata alongside the
# existing physical units. Snapshots make each local batch reviewable/undoable.
phone_intake_batches = Table(
    "phone_intake_batches", metadata,
    Column("request_id", Text, primary_key=True),
    Column("payload_json", Text, nullable=False),
    Column("inventory_ids_json", Text, nullable=False),
    Column("before_snapshot_json", Text, nullable=False),
    Column("after_snapshot_json", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)

Index("inventory_audit_inventory_id_idx", inventory_audit.c.inventory_id)

# The repricer's on/off switch (one row, name "repricer"). No row means on.
repricer_state = Table(
    "repricer_state",
    metadata,
    Column("name", Text, primary_key=True),
    Column("enabled", Boolean, nullable=False),
    Column("changed_by", Text),
    Column("changed_at", Text, nullable=False),
)

# One row per repricer run (completed, failed or skipped).
repricer_runs = Table(
    "repricer_runs",
    metadata,
    Column("run_id", Text, primary_key=True),
    Column("trigger", Text, nullable=False),
    # The StockX request quota resets at 00:00 UTC, so the budget is per UTC day.
    Column("utc_day", Text, nullable=False),
    Column("started_at", Text, nullable=False),
    Column("finished_at", Text),
    Column("status", Text, nullable=False),
    Column("requests_made", Integer, nullable=False, server_default="0"),
    Column("note", Text),
    Column("mode", Text, nullable=False, server_default="shadow"),
)

Index("repricer_runs_utc_day_idx", repricer_runs.c.utc_day)

# One row per listing per completed run: every input and the decision.
# inventory_id is a plain copy (no foreign key) so inventory delete never trips on it.
repricer_decisions = Table(
    "repricer_decisions",
    metadata,
    Column("decision_id", Text, primary_key=True),
    Column("run_id", Text, ForeignKey("repricer_runs.run_id"), nullable=False),
    Column("listing_id", Text, nullable=False),
    Column("inventory_id", Text),
    Column("inventory_type", Text),
    Column("style_code", Text),
    Column("size", Text),
    Column("product_name", Text),
    Column("current_ask", Numeric(12, 2)),
    Column("beat_us", Numeric(12, 2)),
    Column("lowest_ask", Numeric(12, 2)),
    Column("highest_bid", Numeric(12, 2)),
    Column("my_lowest_ask", Numeric(12, 2)),
    Column("floor", Numeric(12, 2)),
    Column("floor_kind", Text),
    # The cost behind the floor, even when a Floor Override sets the floor.
    Column("total_cost", Numeric(12, 2)),
    Column("min_ask", Numeric(12, 2)),
    Column("target", Numeric(12, 2)),
    Column("proposed", Numeric(12, 2)),
    Column("payout_check", Text),
    Column("stockx_payout", Numeric(12, 2)),
    Column("formula_payout", Numeric(12, 2)),
    # Payout at the proposed ask, and the fee settings it was worked out with.
    Column("proposed_payout", Numeric(12, 2)),
    Column("fee_settings", Text),
    Column("action", Text, nullable=False),
    Column("reason", Text),
    Column("detail", Text),
    Column("flagged", Boolean, nullable=False, server_default=false()),
    # A live write begins only after this row has been saved. Null means this
    # was a shadow decision; unresolved attempts block later automatic writes.
    Column("live_status", Text),
    Column("live_operation_id", Text),
    Column("live_checked_at", Text),
    Column("live_note", Text),
)

Index("repricer_decisions_run_id_idx", repricer_decisions.c.run_id)
Index("repricer_decisions_listing_id_idx", repricer_decisions.c.listing_id)

# Shared app activity. A stable source event key makes job retries idempotent;
# IDs are monotonically allocated for newest-first cursor pagination.
activity_events = Table(
    "activity_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_key", Text, nullable=False, unique=True),
    Column("kind", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("severity", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("summary", Text, nullable=False),
    Column("detail", Text),
    Column("action_url", Text),
    Column("occurred_at", Text, nullable=False),
    Column("read_at", Text),
)

# A stable schedule slot is claimed before work starts. A crashed or ambiguous
# run stays visible for review instead of being silently executed twice.
app_job_runs = Table(
    "app_job_runs",
    metadata,
    Column("slot_id", Text, primary_key=True),
    Column("job_name", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("claimed_at", Text, nullable=False),
    Column("finished_at", Text),
    Column("status", Text),
    Column("summary", Text),
    Column("detail", Text),
    Column("error_type", Text),
)

# Endpoint capabilities stay server-side and belong to one Cognito subject.
push_subscriptions = Table(
    "push_subscriptions", metadata,
    Column("id", Text, primary_key=True),
    Column("endpoint", Text, nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("p256dh", Text, nullable=False),
    Column("auth", Text, nullable=False),
    Column("active", Boolean, nullable=False),
    Column("routine_enabled", Boolean, nullable=False, server_default=false()),
    Column("category_preferences", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
)
Index("push_subscriptions_owner_idx", push_subscriptions.c.owner)

# Durable per-device delivery intent. No business payload or endpoint is copied.
push_deliveries = Table(
    "push_deliveries", metadata,
    Column("event_id", Integer, ForeignKey("activity_events.id"), primary_key=True),
    Column("subscription_id", Text, ForeignKey("push_subscriptions.id"), primary_key=True),
    Column("owner", Text, nullable=False),
    Column("subscription_version", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("available_at", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("status_code", Integer),
)
Index("push_deliveries_due_idx", push_deliveries.c.owner,
      push_deliveries.c.state, push_deliveries.c.available_at)

# App-owned scan UUIDs are independent of inventory and provider identifiers.
source_scan_history = Table(
    "source_scan_history", metadata,
    Column("sequence", Integer, primary_key=True, autoincrement=True),
    Column("id", Text, nullable=False, unique=True),
    Column("source", Text, nullable=False),
    Column("category", Text),
    Column("status", Text, nullable=False),
    Column("started_at", Text, nullable=False),
    Column("finished_at", Text),
    Column("result_json", Text),
)
Index("source_scan_history_source_idx", source_scan_history.c.source, source_scan_history.c.sequence)


# Isolated phone packing foundation. Inventory ID remains the physical-unit
# identity; cartons and request IDs have separate meanings. No Sheet/provider
# or inventory status is changed by assigning a pair to a carton.
packing_cartons = Table(
    "packing_cartons", metadata,
    Column("carton_id", Text, primary_key=True),
    Column("create_request_id", Text, nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("label", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)

packing_items = Table(
    "packing_items", metadata,
    Column("assignment_id", Text, primary_key=True),
    Column("carton_id", Text, ForeignKey("packing_cartons.carton_id"), nullable=False),
    Column("inventory_id", Text, ForeignKey("inventory_units.inventory_id"), nullable=False),
    Column("pack_request_id", Text, nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("packed_at", Text, nullable=False),
    Column("unpacked_at", Text),
)

carton_shipments = Table(
    "carton_shipments", metadata,
    Column("shipment_id", Text, primary_key=True),
    Column("carton_id", Text, ForeignKey("packing_cartons.carton_id"), nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("carton_name", Text, nullable=False),
    Column("contents", Text, nullable=False),
    Column("confirmed_carton", Text, nullable=False),
    Column("shipped_at", Text, nullable=False),
)

Index("packing_items_carton_idx", packing_items.c.carton_id)
Index(
    "packing_items_one_active_unit_idx", packing_items.c.inventory_id,
    unique=True,
    sqlite_where=packing_items.c.state == "packed",
    postgresql_where=packing_items.c.state == "packed",
)


# App-owned sales stay distinct from the historical StockX order ledger. This
# first isolated slice records one physical unit per direct sale, by permanent
# inventory ID, and keeps exact reviewed amounts as decimal text.
app_sales = Table(
    "app_sales", metadata,
    Column("sale_id", Text, primary_key=True),
    Column("request_id", Text, nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("channel", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("sold_at", Text, nullable=False),
    Column("item_price", Text, nullable=False),
    Column("net_received", Text),
    Column("platform_fee", Text),
    Column("processing_fee", Text),
    Column("shipping_charged", Text),
    Column("postage_paid", Text),
    Column("sales_tax", Text),
    Column("profit", Text),
    Column("mirror_state", Text, nullable=False),
    Column("review_fingerprint", Text, nullable=False),
    Column("old_values_json", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)

app_sale_items = Table(
    "app_sale_items", metadata,
    Column("sale_id", Text, ForeignKey("app_sales.sale_id"), primary_key=True),
    Column("inventory_id", Text, ForeignKey("inventory_units.inventory_id"), nullable=False),
    # Set when the sale is cancelled; the row stays as history and the unit
    # may be sold again. At most one unreleased item claims a unit.
    Column("released_at", Text),
)
Index("app_sale_items_active_unit_idx", app_sale_items.c.inventory_id, unique=True,
      sqlite_where=app_sale_items.c.released_at.is_(None),
      postgresql_where=app_sale_items.c.released_at.is_(None))


app_shipments = Table(
    "app_shipments", metadata,
    Column("shipment_id", Text, primary_key=True),
    Column("request_id", Text, nullable=False, unique=True),
    Column("owner", Text, nullable=False),
    Column("sale_id", Text, ForeignKey("app_sales.sale_id"), nullable=False),
    Column("carton_id", Text, ForeignKey("packing_cartons.carton_id"), nullable=False),
    Column("inventory_id", Text, ForeignKey("inventory_units.inventory_id"), nullable=False),
    Column("state", Text, nullable=False),
    Column("carrier", Text), Column("service", Text), Column("tracking", Text),
    Column("review_fingerprint", Text, nullable=False), Column("created_at", Text, nullable=False),
)
Index("app_shipments_one_active_unit_idx", app_shipments.c.inventory_id, unique=True,
      sqlite_where=app_shipments.c.state != "failed",
      postgresql_where=app_shipments.c.state != "failed")

# InventoryIQ repricer controls: schedule mode (off/ghost/active) and pause.
# A missing row means the documented default; every change bumps the version.
repricer_app_controls = Table(
    "repricer_app_controls", metadata,
    Column("name", Text, primary_key=True),
    Column("value", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("request_id", Text, nullable=False),
    Column("changed_by", Text, nullable=False),
    Column("changed_at", Text, nullable=False),
)
# Durable request IDs and old values for every confirmed control change.
repricer_control_changes = Table(
    "repricer_control_changes", metadata,
    Column("request_id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("old_value", Text, nullable=False),
    Column("new_value", Text, nullable=False),
    Column("old_version", Integer, nullable=False),
    Column("new_version", Integer, nullable=False),
    Column("changed_by", Text, nullable=False),
    Column("changed_at", Text, nullable=False),
)
