"""Business-scope app controls for the retained inventory operations.

Each control calls the same service function the legacy command calls
(``inventory sync``, ``sales sync``, ``Sheet retry <ID>``, ``Sheet reconciliation`` and
``listing link``), unchanged, under the same process-wide inventory lock. The
app adds only what legacy supplied implicitly:

- a durable app request UUID: a saved request returns its saved outcome and is
  never run again; a claim without a saved result is ``needs_review``;
- for services with a preview (reconcile, listing links), a signed review bound
  to a hash of the previewed plan. Confirm previews again under the lock and
  refuses if the plan changed, then applies exactly that reviewed input (the
  same Sheet rows / the same StockX listing reads), so the service's own old
  value checks remain the final guard;
- a short Activity outcome (counts, affected inventory IDs, next step; no
  provider text) written before replying. An exception after a service started
  is recorded as ``needs_review`` and is never retried automatically.

Construction runs nothing. Only the reviewed standalone handoff injects this
controller; the business factory and the deployed bot path leave it off.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import secrets
import threading
from typing import Callable
from uuid import UUID

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from mobile_app.job_adapters import daily_sync_result, order_sync_result
from mobile_app.job_scheduler import JobResult
from services.activity_events import _payload, record_activity
from services.database_tables import activity_events
from services.inventory_jobs import InventoryBusy, exclusive
from services.inventory_repository import is_valid_inventory_id


SCOPE = "business"
REVIEW_SECONDS = 600
MAX_REVIEW_CHANGES = 200
MAX_IDS = 25
MANUAL_ACTIONS = ("inventory_daily", "stockx_orders")
OPERATIONS = frozenset(MANUAL_ACTIONS + ("sheet_retry", "reconcile_apply", "listing_links", "listing_link"))
TITLES = {
    "inventory_daily": "Inventory sync", "stockx_orders": "StockX order sync",
    "sheet_retry": "Sheet retry", "reconcile_apply": "Reconcile", "listing_links": "Listing links",
    "listing_link": "Listing link",
}
# Exclusive-lock job names; another job that finds the lock taken reports them.
LOCK_NAMES = {name: f"the app {title.lower()}" for name, title in TITLES.items()}
LISTING_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
PENDING_SHEET = frozenset({"pending", "retry_pending"})
UNCERTAIN_NEXT = "Next step: check Activity, the Sheet and the listed items before running it again."
LINK_PLAN_SKIP = ("applied", "requests_made", "sheet", "sheet_repair", "writes_skipped", "conflicts")
MANUAL_LINK_SKIP = ("applied", "sheet")
RECONCILE_SKIP = ("applied", "applied_ids", "conflicts")


class Busy(RuntimeError):
    """Another inventory job (scheduled or manual) holds the inventory lock."""


class ReviewRequired(ValueError):
    """The review expired, belongs to someone else, or the plan changed."""


class _NothingRan(Exception):
    def __init__(self, status, summary):
        super().__init__(summary)
        self.status, self.summary = status, summary


@dataclass(frozen=True)
class OperationServices:
    """The existing service callables; tests inject fakes with the same shape."""
    ensure_valid_token: Callable[[], object]
    daily_sync: Callable[..., object]
    order_sync: Callable[..., object]
    retry_sheet: Callable[..., object]
    reconcile: Callable[..., object]
    compute_reconcile: Callable[..., object]
    link_listings: Callable[..., object]
    link_manually: Callable[..., object]
    repository_factory: Callable[[], object]
    sheet_factory: Callable[[], object]
    reader_factory: Callable[[int], object]
    listing_budget: int = 200

    def __post_init__(self):
        if not all(callable(getattr(self, name)) for name in (
                "ensure_valid_token", "daily_sync", "order_sync", "retry_sheet", "reconcile",
                "compute_reconcile", "link_listings", "link_manually", "repository_factory",
                "sheet_factory", "reader_factory")):
            raise ValueError("Supply every existing business service callable.")
        if type(self.listing_budget) is not int or self.listing_budget < 1:
            raise ValueError("Listing request budget must be a positive integer.")


def existing_operation_services() -> OperationServices:
    """Resolve the legacy commands' own services; importing runs nothing."""
    from services.daily_sync import run_daily_sync
    from services.inventory_reconcile import compute_reconcile, reconcile_sheet_to_db
    from services.inventory_repository import InventoryRepository
    from services.inventory_service import retry_inventory_sheet_sync
    from services.sheets import get_inventory_sheet
    from services.stockx_listing_link import (
        LISTING_REQUEST_BUDGET, link_listing_manually, link_stockx_listings,
    )
    from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders
    from services.stockx_selling import StockxSellingReader
    from utils.stockx_api import ensure_valid_token

    return OperationServices(
        ensure_valid_token=ensure_valid_token, daily_sync=run_daily_sync,
        order_sync=sync_stockx_payout_ready_orders, retry_sheet=retry_inventory_sheet_sync,
        reconcile=reconcile_sheet_to_db, compute_reconcile=compute_reconcile,
        link_listings=link_stockx_listings, link_manually=link_listing_manually,
        repository_factory=InventoryRepository, sheet_factory=get_inventory_sheet,
        reader_factory=lambda budget: StockxSellingReader(max_requests=budget),
        listing_budget=LISTING_REQUEST_BUDGET,
    )


def _request_id(value):
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a new app request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use a new app request UUID.")
    return value


def _inventory_id(value):
    if not isinstance(value, str) or not is_valid_inventory_id(value) or value != value.strip().upper():
        raise ValueError("Use an exact permanent inventory ID.")
    return value


def _listing_id(value):
    if not isinstance(value, str) or not LISTING_ID.fullmatch(value):
        raise ValueError("Use an exact StockX listing ID.")
    return value


def _owner_key(owner):
    # The Cognito subject binds requests; only a one-way key is stored.
    if not isinstance(owner, str) or not owner or len(owner) > 256:
        raise ValueError("Sign in to run business operations.")
    return sha256(f"inventoryiq-owner:{owner}".encode()).hexdigest()[:24]


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def _plan(result, skip):
    data = asdict(result)
    for name in skip:
        data.pop(name, None)
    return _digest(data)


def _ids(values):
    seen = []
    for value in values:
        if isinstance(value, str) and is_valid_inventory_id(value) and value not in seen:
            seen.append(value)
    return seen


def _id_line(ids):
    if not ids:
        return None
    more = f" (+{len(ids) - MAX_IDS} more)" if len(ids) > MAX_IDS else ""
    return "Inventory IDs: " + ", ".join(ids[:MAX_IDS]) + more


def _lines(*lines):
    text = "\n".join(line for line in lines if line)
    return text or None


def _safe_link_error(exc):
    """Service ValueErrors are owner messages; a StockX read error may carry provider text."""
    text = str(exc).replace("`", "")
    if text.startswith("Could not read StockX listing") or len(text) > 200:
        return "Could not read that StockX listing. Check the listing ID and retry."
    return text


class _ReviewedRows:
    """Rows read once from the Sheet; reconcile only reads, never writes."""

    def __init__(self, rows):
        self._rows = [list(row) for row in rows]

    def get_all_values(self):
        return [list(row) for row in self._rows]


class _RecordingReader:
    """Pass-through StockX reader that remembers each GET outcome."""

    def __init__(self, reader):
        self._reader = reader
        self.outcomes = {}

    @property
    def requests_made(self):
        return self._reader.requests_made

    def _call(self, key, function):
        try:
            value = function()
        except Exception as exc:
            self.outcomes[key] = (False, exc)
            raise
        self.outcomes[key] = (True, value)
        return value

    def active_listings(self):
        return self._call(("active_listings",), self._reader.active_listings)

    def listing(self, listing_id):
        return self._call(("listing", listing_id), lambda: self._reader.listing(listing_id))


class _ReplayReader:
    """Replays the confirmed preview's reads, so apply uses the reviewed data."""

    def __init__(self, recorded):
        self._outcomes = dict(recorded.outcomes)
        self.requests_made = recorded.requests_made

    def _replay(self, key):
        if key not in self._outcomes:
            raise RuntimeError("Apply asked for a StockX read that was not reviewed.")
        ok, value = self._outcomes[key]
        if not ok:
            raise value
        return value

    def active_listings(self):
        return self._replay(("active_listings",))

    def listing(self, listing_id):
        return self._replay(("listing", listing_id))


class BusinessOperations:
    """Owner controls for the retained business operations; construction runs nothing."""

    scope = SCOPE

    def __init__(self, *, engine, services: OperationServices):
        if engine is None or not isinstance(services, OperationServices):
            raise ValueError("Supply the shared engine and the existing business services.")
        self.engine = engine
        self.services = services
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="inventoryiq-business-operations")
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inventoryiq-business-ops")
        self._active = set()
        self._lock = threading.Lock()

    # ----- shared plumbing -------------------------------------------------

    @staticmethod
    @contextmanager
    def _exclusive(operation):
        # The same re-entrant process lock the bot's commands and the scheduled
        # job owner use. Never wait: report busy instead of queueing a write.
        # Only acquisition reports busy; nothing inside the body is relabelled.
        manager = exclusive(LOCK_NAMES[operation], wait_seconds=0)
        try:
            manager.__enter__()
        except InventoryBusy as exc:
            raise Busy(str(exc)) from None
        try:
            yield
        finally:
            manager.__exit__(None, None, None)

    def _sign(self, payload):
        return self._signer.dumps(payload)

    def _verify(self, token, expected):
        try:
            if not isinstance(token, str) or len(token) > 2048:
                raise BadSignature("invalid")
            reviewed = self._signer.loads(token, max_age=REVIEW_SECONDS)
        except BadSignature:  # Includes SignatureExpired.
            raise ReviewRequired("Review again before confirming.") from None
        if not isinstance(reviewed, dict) or any(reviewed.get(k) != v for k, v in expected.items()):
            raise ReviewRequired("Review again before confirming.")
        return reviewed

    @staticmethod
    def _binding(owner_key, operation, subject):
        return "\n".join([f"Owner: {owner_key}", f"Operation: {operation}",
                          *(f"{name}: {value}" for name, value in subject)])

    def _saved(self, request_id):
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail,
                                             activity_events.c.status, activity_events.c.summary).where(
                activity_events.c.event_key.in_((f"ops:{request_id}:started",
                                                 f"ops:{request_id}:result")))).all()
        return {row.event_key.rsplit(":", 1)[1]: row for row in rows}

    def _status(self, request_id, saved, binding):
        started = saved.get("started")
        if started is None:
            return None
        if started.detail != binding:
            raise ReviewRequired("This request ID belongs to another operation.")
        result = saved.get("result")
        if result is not None:
            return {"request_id": request_id, "status": result.status, "summary": result.summary}
        with self._lock:
            running = request_id in self._active
        return {"request_id": request_id, "status": "running" if running else "needs_review",
                "summary": None if running else
                f"Outcome uncertain — check before retrying. {UNCERTAIN_NEXT}"}

    def _claim(self, request_id, operation, binding, summary, action_url):
        """Insert the durable start claim; False if another request saved it first."""
        payload = _payload(event_key=f"ops:{request_id}:started", kind=f"manual.{operation}",
                           status="started", severity="info", title=f"{TITLES[operation]} started",
                           summary=summary, detail=binding, action_url=action_url)
        with self.engine.begin() as connection:
            if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                connection.exec_driver_sql("BEGIN")
            try:
                with connection.begin_nested():
                    connection.execute(activity_events.insert().values(
                        **payload, occurred_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds")))
            except IntegrityError:
                return False
        with self._lock:
            self._active.add(request_id)
        return True

    def _record(self, request_id, operation, status, summary, detail, action_url):
        severity = {"succeeded": "info", "skipped": "info", "failed": "error"}.get(status, "warning")
        with self.engine.begin() as connection:
            record_activity(connection, event_key=f"ops:{request_id}:result", kind=f"manual.{operation}",
                            status=status, severity=severity, title=f"{TITLES[operation]} result",
                            summary=summary[:500], detail=detail, action_url=action_url)

    def _finish(self, request_id, operation, action_url, body):
        """Run ``body`` after a claim and save its outcome before replying."""
        try:
            try:
                status, summary, detail = body()
            except _NothingRan as stopped:
                status, summary, detail = stopped.status, stopped.summary, None
            except Exception:
                status = "needs_review"
                summary = f"{TITLES[operation]} outcome uncertain — check before retrying."
                detail = UNCERTAIN_NEXT
            try:
                self._record(request_id, operation, status, summary, detail, action_url)
            except Exception:
                # The claim stays without a result and reads as needs_review.
                status = "needs_review"
                summary = "Outcome could not be saved. Check before retrying."
            return {"request_id": request_id, "status": status, "summary": summary}
        finally:
            with self._lock:
                self._active.discard(request_id)

    def _replay_or_new(self, request_id, binding):
        """A saved request returns its outcome; a different binding is refused."""
        return self._status(request_id, self._saved(request_id), binding)

    # ----- manual inventory and order sync ---------------------------------

    def submit(self, *, owner, action, request_id):
        if action not in MANUAL_ACTIONS:
            raise ValueError("Choose inventory sync or StockX order sync.")
        okey, request_id = _owner_key(owner), _request_id(request_id)
        binding = self._binding(okey, action, ())
        prior = self._replay_or_new(request_id, binding)
        if prior is not None:
            return prior
        # Report busy without claiming; a scheduled run of the same job holds
        # the lock for its whole duration.
        with self._exclusive(action):
            pass
        if not self._claim(request_id, action, binding, f"{TITLES[action]} requested from the app.",
                           "/activity"):
            return self._replay_or_new(request_id, binding)
        try:
            self._pool.submit(self._finish, request_id, action, "/activity",
                              lambda: self._run_job(action))
        except RuntimeError:
            with self._lock:
                self._active.discard(request_id)
            return {"request_id": request_id, "status": "needs_review",
                    "summary": "The job could not start. Check Activity before retrying."}
        return {"request_id": request_id, "status": "running", "summary": None}

    def _run_job(self, action):
        try:
            lock = self._exclusive(action)
            lock.__enter__()
        except Busy:
            raise _NothingRan("skipped", "Another inventory job was running. Nothing ran; try again shortly.")
        try:
            return self._run_locked_job(action)
        finally:
            lock.__exit__(None, None, None)

    def _run_locked_job(self, action):
        services = self.services
        try:
            # Same fresh token check as inventory sync / sales sync before the service.
            services.ensure_valid_token()
        except Exception:
            raise _NothingRan("failed", "StockX sign-in check failed. Nothing ran.") from None
        if action == "inventory_daily":
            result = services.daily_sync()
            job = daily_sync_result(result)
            links = getattr(result, "links", None)
            ids = _ids([*(getattr(getattr(result, "reconcile", None), "applied_ids", None) or ()),
                        *(entry.get("inventory_id") for entry in getattr(links, "linked", None) or ()),
                        *(entry.get("inventory_id") for entry in getattr(links, "unlinked_stale", None) or ())])
        else:
            result = services.order_sync()
            job = order_sync_result(result)
            ids = _ids(getattr(update, "inventory_id", None) for update in getattr(result, "updated", None) or ())
        return self._job_outcome(job, ids)

    @staticmethod
    def _job_outcome(job: JobResult, ids):
        next_step = (None if job.status == "succeeded" else
                     "Next step: open the listed items and Activity, fix the cause, then run it again.")
        return job.status, job.summary or "Job finished.", _lines(job.detail, _id_line(ids), next_step)

    def status(self, *, owner, request_id, operations=OPERATIONS):
        okey, request_id = _owner_key(owner), _request_id(request_id)
        saved = self._saved(request_id)
        started = saved.get("started")
        if started is None:
            return None
        lines = started.detail.split("\n")
        if len(lines) < 2 or lines[0] != f"Owner: {okey}" or lines[1].removeprefix("Operation: ") not in operations:
            return None
        value = self._status(request_id, saved, started.detail)
        subject = dict(line.split(": ", 1) for line in lines[2:] if ": " in line)
        value["operation"] = lines[1].removeprefix("Operation: ")
        if "Inventory ID" in subject:
            value["inventory_id"] = subject["Inventory ID"]
        if "Listing ID" in subject:
            value["listing_id"] = subject["Listing ID"]
        return value

    # ----- ID-scoped Sheet retry (Sheet retry <ID>) --------------------

    def _retry_unit(self, repository, inventory_id):
        unit = repository.get(inventory_id)
        if unit is None:
            raise ValueError("Inventory ID was not found.")
        if unit.identity_hold or unit.sheet_sync_status not in PENDING_SHEET:
            raise ValueError("This unit has no pending Sheet update to retry.")
        return unit, _digest(asdict(unit))

    def review_sheet_retry(self, *, owner, inventory_id):
        okey, inventory_id = _owner_key(owner), _inventory_id(inventory_id)
        unit, before = self._retry_unit(self.services.repository_factory(), inventory_id)
        token = self._sign({"op": "sheet_retry", "owner": okey, "inventory_id": inventory_id, "plan": before})
        return {"scope": SCOPE, "inventory_id": inventory_id, "sheet_sync_status": unit.sheet_sync_status,
                "sheet_pending_fields": unit.sheet_pending_fields, "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_sheet_retry(self, *, owner, inventory_id, request_id, review_token):
        okey, inventory_id, request_id = _owner_key(owner), _inventory_id(inventory_id), _request_id(request_id)
        binding = self._binding(okey, "sheet_retry", (("Inventory ID", inventory_id),))
        prior = self._replay_or_new(request_id, binding)
        if prior is not None:
            return prior
        reviewed = self._verify(review_token, {"op": "sheet_retry", "owner": okey, "inventory_id": inventory_id})
        action_url = f"/stock/{inventory_id}"
        with self._exclusive("sheet_retry"):
            repository = self.services.repository_factory()
            try:
                _, before = self._retry_unit(repository, inventory_id)
            except ValueError:
                raise ReviewRequired("The unit changed. Review it again before retrying.") from None
            if before != reviewed["plan"]:
                raise ReviewRequired("The unit changed. Review it again before retrying.")
            sheet = self.services.sheet_factory()
            if not self._claim(request_id, "sheet_retry", binding,
                               f"Sheet retry requested for {inventory_id}.", action_url):
                return self._replay_or_new(request_id, binding)

            def body():
                results = self.services.retry_sheet(inventory_id, sheet=sheet, repository=repository)
                saved = repository.get(inventory_id)
                ok = (isinstance(results, list) and len(results) == 1
                      and getattr(results[0], "inventory_id", None) == inventory_id
                      and results[0].sheet_synced is True and not results[0].already_synced
                      and saved is not None and saved.sheet_sync_status == "synced")
                if ok:
                    return "succeeded", f"Sheet updated for {inventory_id}.", None
                return ("needs_review", f"Sheet retry for {inventory_id} did not complete; it stays pending.",
                        f"Next step: open {inventory_id}, check its Sheet row, then review a new retry.")

            value = self._finish(request_id, "sheet_retry", action_url, body)
        return {**value, "inventory_id": inventory_id}

    # ----- reconcile preview and reviewed apply (Sheet reconciliation) ---------

    def _reconcile_plan(self, repository, rows):
        from mobile_app.reconcile_preview import ISSUES, _value

        services = self.services
        preview = services.reconcile(apply=False, sheet=_ReviewedRows(rows), repository=repository)
        units = {unit.inventory_id: unit for unit in repository.list_units()}
        _, changes = services.compute_reconcile(rows, units)
        entries = [{"inventory_id": inventory_id, "field": change.field,
                    "old_value": _value(change.field, change.old_value),
                    "new_value": _value(change.field, change.new_value)}
                   for inventory_id in sorted(changes) for change in changes[inventory_id]]
        issues = {name: len(getattr(preview, name)) for name in ISSUES}
        issues["floor_override_column_missing"] = int(preview.floor_override_column_missing)
        plan = _digest([_plan(preview, RECONCILE_SKIP),
                        {key: [asdict(change) for change in value] for key, value in changes.items()}])
        eligible = (bool(entries) and len(entries) <= MAX_REVIEW_CHANGES
                    and all("Unavailable" not in (e["old_value"], e["new_value"]) for e in entries))
        return plan, entries, issues, eligible, changes

    def review_reconcile(self, *, owner):
        okey = _owner_key(owner)
        with self._exclusive("reconcile_apply"):
            repository = self.services.repository_factory()
            rows = self.services.sheet_factory().get_all_values()
            plan, entries, issues, eligible, _ = self._reconcile_plan(repository, rows)
        token = self._sign({"op": "reconcile_apply", "owner": okey, "plan": plan}) if eligible else None
        return {"scope": SCOPE, "changes": entries[:MAX_REVIEW_CHANGES], "change_count": len(entries),
                "issue_counts": issues, "eligible": eligible, "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_reconcile(self, *, owner, request_id, review_token):
        okey, request_id = _owner_key(owner), _request_id(request_id)
        binding = self._binding(okey, "reconcile_apply", ())
        prior = self._replay_or_new(request_id, binding)
        if prior is not None:
            return prior
        reviewed = self._verify(review_token, {"op": "reconcile_apply", "owner": okey})
        services = self.services
        with self._exclusive("reconcile_apply"):
            repository = services.repository_factory()
            rows = services.sheet_factory().get_all_values()
            plan, entries, _, eligible, changes = self._reconcile_plan(repository, rows)
            if plan != reviewed["plan"] or not eligible:
                raise ReviewRequired("The Sheet or inventory changed. Review reconcile again.")
            if not self._claim(request_id, "reconcile_apply", binding,
                               "Reviewed reconcile requested from the app.", "/reconcile"):
                return self._replay_or_new(request_id, binding)
            outcome = {}

            def body():
                # The exact reviewed rows; DB old-value checks stay in the service.
                result = services.reconcile(apply=True, sheet=_ReviewedRows(rows), repository=repository)
                applied = _ids(result.applied_ids or ())
                after = {unit.inventory_id: unit for unit in repository.list_units()}
                _, remaining = services.compute_reconcile(rows, after)
                outcome.update(changed_units=len(applied), second_preview_noop=not remaining)
                lines = _lines(f"Changed units: {len(applied)}", f"Field changes reviewed: {len(entries)}",
                               f"Reviewed plan: {plan[:16]}", _id_line(applied))
                if result.applied is not True or result.conflicts or remaining:
                    return ("needs_review",
                            "Reconcile saved only part of the review or a second preview still shows changes.",
                            _lines(lines, f"Conflicts: {len(result.conflicts or ())}",
                                   "Next step: review reconcile again and check the listed items."))
                return "succeeded", f"Reconciled {len(applied)} units; a second preview was clear.", lines

            value = self._finish(request_id, "reconcile_apply", "/reconcile", body)
        return {**value, **outcome}

    # ----- automatic listing links (listing link [apply]) ------------------

    def _links_plan(self, repository, sheet):
        services = self.services
        services.ensure_valid_token()
        reader = _RecordingReader(services.reader_factory(services.listing_budget))
        preview = services.link_listings(apply=False, reader=reader, sheet=sheet, repository=repository)
        return _plan(preview, LINK_PLAN_SKIP), preview, reader

    @staticmethod
    def _links_view(preview):
        linked = [{"inventory_id": e.get("inventory_id"), "listing_id": e.get("listing_id"),
                   "new_status": e.get("new_status")} for e in preview.linked]
        stale = [{"inventory_id": e.get("inventory_id"), "listing_id": e.get("listing_id")}
                 for e in preview.unlinked_stale]
        issues = {name: len(getattr(preview, name)) for name in (
            "on_unavailable_units", "held", "unmatched", "awaiting_sale_sync", "stale_check_failed",
            "not_in_sheet")}
        return linked, stale, issues

    def review_links(self, *, owner):
        okey = _owner_key(owner)
        with self._exclusive("listing_links"):
            repository = self.services.repository_factory()
            plan, preview, _ = self._links_plan(repository, self.services.sheet_factory())
        linked, stale, issues = self._links_view(preview)
        eligible = bool(linked or stale) and len(linked) + len(stale) <= MAX_REVIEW_CHANGES
        token = self._sign({"op": "listing_links", "owner": okey, "plan": plan}) if eligible else None
        products = {}
        for entry in (*linked, *stale):
            try:
                unit = repository.get(entry["inventory_id"])
                if unit:
                    products[entry["inventory_id"]] = {name: getattr(unit, name, None) for name in ("product_name", "style_code", "size")}
            except Exception:
                continue
        return {"scope": SCOPE, "linked": linked[:MAX_REVIEW_CHANGES], "unlinked_stale": stale[:MAX_REVIEW_CHANGES], "products": products,
                "issue_counts": issues, "eligible": eligible, "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_links(self, *, owner, request_id, review_token):
        okey, request_id = _owner_key(owner), _request_id(request_id)
        binding = self._binding(okey, "listing_links", ())
        prior = self._replay_or_new(request_id, binding)
        if prior is not None:
            return prior
        reviewed = self._verify(review_token, {"op": "listing_links", "owner": okey})
        services = self.services
        with self._exclusive("listing_links"):
            repository, sheet = services.repository_factory(), services.sheet_factory()
            plan, _, recorded = self._links_plan(repository, sheet)
            if plan != reviewed["plan"]:
                raise ReviewRequired("StockX listings or inventory changed. Review links again.")
            if not self._claim(request_id, "listing_links", binding,
                               "Reviewed listing links requested from the app.", "/operations"):
                return self._replay_or_new(request_id, binding)

            def body():
                result = services.link_listings(apply=True, reader=_ReplayReader(recorded), sheet=sheet,
                                                repository=repository)
                ids = _ids([*(e.get("inventory_id") for e in result.linked),
                            *(e.get("inventory_id") for e in result.unlinked_stale)])
                sheet_issue = any(getattr(part, name, None) for part in (result.sheet, result.sheet_repair)
                                  for name in ("error", "not_in_sheet", "duplicate_rows", "moved",
                                               "overwritten", "missing_columns"))
                lines = _lines(f"Linked listings: {len(result.linked)}",
                               f"Removed stale links: {len(result.unlinked_stale)}",
                               f"Held for review: {len(result.held)}", f"Unmatched listings: {len(result.unmatched)}",
                               _id_line(ids))
                if (result.applied is not True or result.conflicts or result.writes_skipped
                        or result.on_unavailable_units or result.stale_check_failed or sheet_issue):
                    return ("needs_review", "Listing links need review: some links or Sheet updates were not saved.",
                            _lines(lines, f"Conflicts: {len(result.conflicts or ())}",
                                   "Next step: open the listed items and review links again."))
                return "succeeded", f"Saved {len(result.linked)} links and removed {len(result.unlinked_stale)}.", lines

            value = self._finish(request_id, "listing_links", "/operations", body)
        return value

    # ----- manual listing link (listing link <listing> <ID> CONFIRM) -------

    def _manual_plan(self, repository, sheet, listing_id, inventory_id):
        services = self.services
        services.ensure_valid_token()
        reader = _RecordingReader(services.reader_factory(1))
        try:
            preview = services.link_manually(listing_id, inventory_id, apply=False, reader=reader,
                                             sheet=sheet, repository=repository)
        except ValueError as exc:
            raise ValueError(_safe_link_error(exc)) from None
        return _plan(preview, MANUAL_LINK_SKIP), preview, reader

    def review_link(self, *, owner, inventory_id, listing_id):
        okey = _owner_key(owner)
        inventory_id, listing_id = _inventory_id(inventory_id), _listing_id(listing_id)
        with self._exclusive("listing_link"):
            plan, preview, _ = self._manual_plan(self.services.repository_factory(),
                                                 self.services.sheet_factory(), listing_id, inventory_id)
        changes = []
        if preview.moved_from:
            changes.append({"inventory_id": preview.moved_from, "field": "stockx_listing_id",
                            "old_value": listing_id, "new_value": None})
        changes.append({"inventory_id": inventory_id, "field": "stockx_listing_id",
                        "old_value": preview.replaced_listing_id, "new_value": listing_id})
        if preview.new_status:
            changes.append({"inventory_id": inventory_id, "field": "status",
                            "old_value": preview.status, "new_value": preview.new_status})
        token = self._sign({"op": "listing_link", "owner": okey, "inventory_id": inventory_id,
                            "listing_id": listing_id, "plan": plan})
        return {"scope": SCOPE, "inventory_id": inventory_id, "listing_id": listing_id, "changes": changes,
                "review_token": token, "expires_in_seconds": REVIEW_SECONDS}

    def confirm_link(self, *, owner, inventory_id, listing_id, request_id, review_token):
        okey, request_id = _owner_key(owner), _request_id(request_id)
        inventory_id, listing_id = _inventory_id(inventory_id), _listing_id(listing_id)
        binding = self._binding(okey, "listing_link", (("Inventory ID", inventory_id), ("Listing ID", listing_id)))
        prior = self._replay_or_new(request_id, binding)
        if prior is not None:
            return {**prior, "inventory_id": inventory_id, "listing_id": listing_id}
        reviewed = self._verify(review_token, {"op": "listing_link", "owner": okey,
                                               "inventory_id": inventory_id, "listing_id": listing_id})
        services = self.services
        action_url = f"/stock/{inventory_id}"
        with self._exclusive("listing_link"):
            repository, sheet = services.repository_factory(), services.sheet_factory()
            try:
                plan, _, recorded = self._manual_plan(repository, sheet, listing_id, inventory_id)
            except ValueError:
                raise ReviewRequired("The listing or unit changed. Review the link again.") from None
            if plan != reviewed["plan"]:
                raise ReviewRequired("The listing or unit changed. Review the link again.")
            if not self._claim(request_id, "listing_link", binding,
                               f"Listing link requested for {inventory_id}.", action_url):
                return {**self._replay_or_new(request_id, binding),
                        "inventory_id": inventory_id, "listing_id": listing_id}

            def body():
                result = services.link_manually(listing_id, inventory_id, apply=True,
                                                reader=_ReplayReader(recorded), sheet=sheet, repository=repository)
                ids = _ids([inventory_id, result.moved_from])
                written = getattr(result.sheet, "written", None)
                lines = _lines(_id_line(ids), "Sheet: updated" if written else "Sheet: update pending")
                if result.applied is not True:
                    return ("needs_review", f"Listing link for {inventory_id} was not saved.",
                            _lines(lines, f"Next step: open {inventory_id} and review the link again."))
                if not written or any(getattr(result.sheet, name, None) for name in (
                        "error", "not_in_sheet", "duplicate_rows", "moved", "overwritten", "missing_columns")):
                    return ("needs_review", f"Listing linked to {inventory_id}; its Sheet update is pending.",
                            _lines(lines, f"Next step: open {inventory_id} and retry its Sheet update."))
                return "succeeded", f"Listing linked to {inventory_id}.", lines

            value = self._finish(request_id, "listing_link", action_url, body)
        return {**value, "inventory_id": inventory_id, "listing_id": listing_id}

    def close(self):
        self._pool.shutdown(wait=True, cancel_futures=True)


def register_business_operations(app, *, controller):
    """Business routes reusing the isolated route shapes; signed-in owner only."""
    import hmac
    import time
    from flask import jsonify, render_template, request, session
    from mobile_app.stockx_order_review import ORDER_NUMBER, StockxOrderReview

    if not isinstance(controller, BusinessOperations) or controller.scope != SCOPE:
        raise ValueError("Supply the explicit business operations controller.")
    order_review = StockxOrderReview(controller.engine, controller.services)

    def owner():
        if session.get("business_user") and session.get("business_until", 0) > time.time():
            return str(session["business_user"])
        return None

    def access(writing=False):
        if owner() is None:
            return jsonify(error="Sign-in expired. Open /login to sign in again."), 401
        origin = app.extensions.get("business_auth_origin")
        supplied = request.headers.get("Origin")
        if (not origin or not request.is_secure or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (writing and supplied != origin) or (supplied is not None and supplied != origin)):
            return jsonify(error="Open business operations from this app."), 403
        if writing:
            expected = session.get("business_operations_csrf")
            provided = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str)
                    or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload Operations before running this."), 403

    def config(**extra):
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Configuration takes no parameters."), 400
        if "business_operations_csrf" not in session:
            session["business_operations_csrf"] = secrets.token_urlsafe(32)
        return jsonify(enabled=True, scope=SCOPE, csrf_token=session["business_operations_csrf"], **extra)

    def body(keys, size):
        if (request.args or not request.is_json or request.content_length is None
                or request.content_length > size):
            return None
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) != keys | {"scope"} or data["scope"] != SCOPE:
            return None
        return {key: value for key, value in data.items() if key != "scope"}

    def call(function, *, success=200, **kwargs):
        try:
            return jsonify(**function(owner=owner(), **kwargs)), success
        except (Busy, InventoryBusy) as exc:
            return jsonify(error=f"Busy: {exc}"[:200]), 409
        except ValueError as exc:  # Includes ReviewRequired; messages are app-owned.
            return jsonify(error=str(exc)[:200]), 409
        except Exception:
            return jsonify(error="Outcome unavailable. Check Activity before trying again."), 503

    def status(request_id, operations, missing):
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Status takes no parameters."), 400
        try:
            value = controller.status(owner=owner(), request_id=request_id, operations=operations)
        except ValueError:
            value = None
        except Exception:
            return jsonify(error="Saved status is unavailable."), 503
        return jsonify(**value) if value else (jsonify(error=missing), 404)

    @app.get("/stockx-order/<order_number>")
    def business_stockx_order_page(order_number):
        if not owner() or not app.extensions.get("business_auth_origin"):
            return "Sign in to review StockX orders.", 401
        if not ORDER_NUMBER.fullmatch(order_number):
            return "Order not found.", 404
        session.setdefault("business_operations_csrf", secrets.token_urlsafe(32))
        return render_template("stockx-order-review.html", current_section="activity", order_number=order_number,
                               can_add=app.extensions.get("business_purchase_intake") is True,
                               csrf_token=session["business_operations_csrf"])

    @app.get("/api/operations/stockx-order/<order_number>")
    def business_stockx_order_state(order_number):
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args or not ORDER_NUMBER.fullmatch(order_number):
            return jsonify(error="Choose one StockX order."), 400
        return call(order_review.state, order_number=order_number)

    @app.post("/api/operations/stockx-order/<order_number>/<action>")
    def business_stockx_order_action(order_number, action):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if action not in {"review", "confirm"} or not ORDER_NUMBER.fullmatch(order_number):
            return jsonify(error="Choose one StockX order."), 400
        fields = {"inventory_id", "review_token"} if action == "confirm" else {"inventory_id"}
        data = body(fields, 2500)
        if data is None or not all(isinstance(value, str) for value in data.values()):
            return jsonify(error="Review one exact order and inventory pair."), 400
        return call(getattr(order_review, action), order_number=order_number, **data)

    # Manual inventory and order sync (same shape as the isolated manual jobs).
    @app.get("/api/operations/manual/config")
    def business_manual_config():
        return config(actions=list(MANUAL_ACTIONS))

    @app.post("/api/operations/manual/<action>")
    def business_manual_start(action):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id"}, 256)
        if action not in MANUAL_ACTIONS or data is None:
            return jsonify(error="Choose inventory sync or StockX order sync."), 400
        return call(controller.submit, success=202, action=action, request_id=data["request_id"])

    @app.get("/api/operations/manual/<request_id>")
    def business_manual_status(request_id):
        return status(request_id, frozenset(MANUAL_ACTIONS), "Job request was not found.")

    # ID-scoped Sheet retry.
    @app.get("/api/operations/sheet-retry/config")
    def business_sheet_retry_config():
        return config()

    @app.post("/api/operations/sheet-retry/review")
    def business_sheet_retry_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"inventory_id"}, 256)
        if data is None:
            return jsonify(error="Review one inventory ID."), 400
        return call(controller.review_sheet_retry, inventory_id=data["inventory_id"])

    @app.post("/api/operations/sheet-retry/confirm")
    def business_sheet_retry_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"inventory_id", "request_id", "review_token"}, 3000)
        if data is None:
            return jsonify(error="Confirm one reviewed retry."), 400
        return call(controller.confirm_sheet_retry, success=202, **data)

    @app.get("/api/operations/sheet-retry/<request_id>")
    def business_sheet_retry_status(request_id):
        return status(request_id, frozenset({"sheet_retry"}), "Retry request was not found.")

    # Reconcile preview and reviewed apply.
    @app.get("/api/operations/reconcile-apply/config")
    def business_reconcile_config():
        return config()

    @app.post("/api/operations/reconcile-apply/review")
    def business_reconcile_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if body(set(), 100) is None:
            return jsonify(error="Review the current Sheet and inventory."), 400
        return call(controller.review_reconcile)

    @app.post("/api/operations/reconcile-apply/confirm")
    def business_reconcile_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id", "review_token"}, 3000)
        if data is None:
            return jsonify(error="Confirm a reviewed reconcile."), 400
        return call(controller.confirm_reconcile, **data)

    @app.get("/api/operations/reconcile-apply/<request_id>")
    def business_reconcile_status(request_id):
        return status(request_id, frozenset({"reconcile_apply"}), "Reconcile request was not found.")

    # Automatic and manual listing links.
    @app.get("/api/operations/listing-links/config")
    def business_listing_links_config():
        return config(automatic=True)

    @app.post("/api/operations/listing-links/review")
    def business_listing_link_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"inventory_id", "listing_id"}, 3000)
        if data is None:
            return jsonify(error="Review one listing and inventory ID."), 400
        return call(controller.review_link, **data)

    @app.post("/api/operations/listing-links/confirm")
    def business_listing_link_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"inventory_id", "listing_id", "request_id", "review_token"}, 3000)
        if data is None:
            return jsonify(error="Review one listing and inventory ID."), 400
        return call(controller.confirm_link, **data)

    @app.post("/api/operations/listing-links/auto/review")
    def business_listing_links_auto_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if body(set(), 100) is None:
            return jsonify(error="Review all active listings."), 400
        return call(controller.review_links)

    @app.post("/api/operations/listing-links/auto/confirm")
    def business_listing_links_auto_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id", "review_token"}, 3000)
        if data is None:
            return jsonify(error="Confirm reviewed listing links."), 400
        return call(controller.confirm_links, **data)

    @app.get("/api/operations/listing-links/requests/<request_id>")
    def business_listing_links_status(request_id):
        return status(request_id, frozenset({"listing_link", "listing_links"}), "Link request was not found.")
