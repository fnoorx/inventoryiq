"""Read-only, cursor-based activity history for the shared app."""

from contextlib import contextmanager
from itertools import islice

from sqlalchemy import MetaData, Table, and_, func, inspect, literal, not_, or_, select

from mobile_app.activity_actions import ActivityActions, VERIFIABLE_KINDS
from mobile_app.activity_attention import (
    ATTENTION_STATUSES, JOURNAL_KINDS, QUIET_STATUSES, attention_issue_key, order_sync_issues,
)
from services.database_tables import app_sale_items, app_sales, inventory_units, processed_stockx_orders


class ActivityUnavailable(RuntimeError):
    pass


class ActivityBrowser:
    def __init__(self, engine):
        self.engine = engine

    @contextmanager
    def _read(self):
        with self.engine.connect() as connection, connection.begin():
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("PRAGMA query_only = ON")
                if not connection.connection.driver_connection.in_transaction:
                    connection.exec_driver_sql("BEGIN")
            else:
                raise ValueError("Activity browsing supports SQLite and PostgreSQL only.")
            try:
                yield connection
            finally:
                # SQLAlchemy may pool a writable SQLite connection. Restore its
                # setting after this read so later, unrelated local writes work.
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("PRAGMA query_only = OFF")

    @staticmethod
    def _attention(events, connection, sale_owner, *, include_reviewed=False):
        reasons = [
            events.c.status.in_(tuple(ATTENTION_STATUSES)),
            and_(events.c.kind == "feed.scan", events.c.status == "skipped",
                 events.c.event_key.like("feed:%:not_started")),
        ]
        if sale_owner and all(inspect(connection).has_table(name) for name in ("app_sales", "app_sale_items")):
            active_sale = select(app_sales.c.sale_id).join(
                app_sale_items, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
                    events.c.action_url == literal("/direct-sales?sale=") + app_sales.c.sale_id,
                    app_sales.c.owner == sale_owner, app_sales.c.channel == "direct", app_sales.c.state == "sold",
                    app_sale_items.c.released_at.is_(None),
                    or_(app_sales.c.net_received.is_(None), app_sales.c.mirror_state != "synced"),
                ).exists()
            reasons.append(and_(events.c.kind == "sale.direct", events.c.status == "completed", active_sale))
        candidates = or_(*reasons)
        return candidates if include_reviewed else and_(events.c.read_at.is_(None), candidates)

    @staticmethod
    def _quiet(events):
        return and_(events.c.status.in_(tuple(QUIET_STATUSES)), events.c.severity == "info")

    @staticmethod
    def _rows(connection, events, statement):
        """Page through a single read snapshot while allowing exact lookup queries."""
        while True:
            rows = connection.execute(statement.order_by(events.c.id.desc()).limit(64)).mappings().all()
            yield from rows
            if len(rows) < 64:
                return
            statement = statement.where(events.c.id < rows[-1]["id"])

    def _open_attention(self, connection, events, statement, actions, *, after=None, include_actions=True):
        seen = set()
        matched_orders = None
        for row in self._rows(connection, events, statement):
            verifiable = row["kind"] in VERIFIABLE_KINDS or row["kind"].startswith(("sale.", "repricer"))
            action = actions.for_event(row) if actions is not None and verifiable else None
            if action and action.get("resolution_verified"):
                continue
            orders, only_orders = order_sync_issues(row)
            if orders and actions is not None and "stockx_order_review" in actions.features:
                if matched_orders is None:
                    matched_orders = self._matched_stockx_orders(connection, actions)
                seen.update(("stockx_order", number) for number in orders if number in matched_orders)
            keys = {("stockx_order", order) for order in orders}
            if not only_orders:
                keys.add(attention_issue_key(row, action))
            fresh = keys - seen
            seen.update(keys)
            # A reviewed occurrence closes older copies. A newer repeat can reopen it.
            if not fresh or row["read_at"] is not None or (after is not None and row["id"] >= after):
                continue
            row = dict(row)
            if actions is not None and include_actions:
                row["attention_action"] = action if verifiable else actions.for_event(row)
            if orders:
                new_orders = [order for order in orders if ("stockx_order", order) in fresh]
                if only_orders:
                    row["title"] = (f"StockX order {new_orders[0]}" if len(new_orders) == 1
                                    else f"{len(new_orders)} StockX orders need review")
                    row["detail"] = "\n".join(orders[order] for order in new_orders)
                else:
                    duplicates = {orders[order] for order in orders if order not in new_orders}
                    row["detail"] = "\n".join(line for line in row["detail"].splitlines() if line not in duplicates)
            yield row

    @staticmethod
    def _matched_stockx_orders(connection, actions):
        if not all(actions.schema.has_table(table.name) for table in (inventory_units, processed_stockx_orders)):
            return set()
        return set(connection.scalars(select(processed_stockx_orders.c.order_number).join(
            inventory_units, inventory_units.c.order_number == processed_stockx_orders.c.order_number,
        ).where(inventory_units.c.status == "Sold", inventory_units.c.platform.like("StockX%"))))

    def counts(self, *, action_features=None, sale_owner=None):
        """Unreviewed attention items and quiet routine items, excluding private journals."""
        with self._read() as connection:
            if not inspect(connection).has_table("activity_events"):
                raise ActivityUnavailable("Activity history has not been activated for this database.")
            events = Table("activity_events", MetaData(), autoload_with=connection)
            visible = events.c.kind.not_in(JOURNAL_KINDS)
            needs_attention = self._attention(events, connection, sale_owner)
            actions = ActivityActions(connection, events, action_features, sale_owner) if action_features is not None else None
            candidates = select(events).where(visible, self._attention(events, connection, sale_owner, include_reviewed=True))
            attention = sum(1 for _ in self._open_attention(connection, events, candidates, actions, include_actions=False))
            routine = connection.scalar(select(func.count()).select_from(events).where(
                visible, self._quiet(events), not_(needs_attention)))
        return {"attention_count": attention, "routine_count": routine}

    def browse(self, *, after="", limit=25, view="all", include_routine=True, event="", action_features=None, sale_owner=None):
        if view not in ("all", "attention") or type(include_routine) is not bool:
            raise ValueError("Choose a valid activity view.")
        if after not in (None, ""):
            if (not isinstance(after, str) or len(after) > 19 or not after.isascii()
                    or not after.isdecimal() or not 1 <= int(after) <= 9_223_372_036_854_775_807):
                raise ValueError("Use a valid activity cursor.")
            after = int(after)
        else:
            after = None
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("Use 1 to 50 activity events per page.")
        if event and (after is not None or not isinstance(event, str) or len(event) > 16 or
                      not event.isascii() or not event.isdecimal() or not 1 <= int(event) <= 9_007_199_254_740_991):
            raise ValueError("Use a valid activity event ID.")
        with self._read() as connection:
            if not inspect(connection).has_table("activity_events"):
                raise ActivityUnavailable("Activity history has not been activated for this database.")
            events = Table("activity_events", MetaData(), autoload_with=connection)
            statement = select(*(events.c[name] for name in (
                "id", "event_key", "kind", "status", "severity", "title", "summary", "detail",
                "occurred_at", "action_url", "read_at",
            ))).where(events.c.kind.not_in(JOURNAL_KINDS))
            attention_view = view == "attention" and not event
            if event:
                statement = statement.where(events.c.id == int(event))
            elif attention_view:
                statement = statement.where(self._attention(events, connection, sale_owner, include_reviewed=True))
            elif not include_routine:
                statement = statement.where(or_(not_(self._quiet(events)), self._attention(events, connection, sale_owner)))
            if after is not None and not attention_view:
                statement = statement.where(events.c.id < after)
            if action_features is not None:
                actions = ActivityActions(connection, events, action_features, sale_owner)
            else:
                actions = None
            if attention_view:
                rows = list(islice(self._open_attention(connection, events, statement, actions, after=after), limit + 1))
            else:
                rows = [dict(row) for row in connection.execute(
                    statement.order_by(events.c.id.desc()).limit(limit + 1)).mappings().all()]
                if actions is not None:
                    for row in rows[:limit]:
                        if event or row["status"] in ATTENTION_STATUSES or row["kind"] in {"feed.scan", "sale.direct"}:
                            row["attention_action"] = actions.for_event(row)
        result = rows[:limit]
        for row in result:
            row.pop("event_key")
        return {"events": result, "next_after": result[-1]["id"] if len(rows) > limit else None}
