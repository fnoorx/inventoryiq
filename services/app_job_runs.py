"""Persistent schedule claims and activity outcomes for a single app writer."""

from datetime import date, datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from services.activity_events import record_activity
from services.database_tables import app_job_runs


DAILY_NAMES = frozenset({"inventory_daily", "repricer_morning", "repricer_evening",
                         "activity_digest"})
JOB_NAMES = DAILY_NAMES | {"stockx_orders"}
TITLES = {
    "inventory_daily": "Inventory sync",
    "stockx_orders": "StockX order sync",
    "repricer_morning": "Morning repricer",
    "repricer_evening": "Evening repricer",
    "activity_digest": "Daily activity digest",
}
STATUSES = frozenset({"succeeded", "failed", "skipped", "needs_review"})


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Job times must be timezone-aware.")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _slot_name(slot_id):
    if not isinstance(slot_id, str) or len(slot_id) > 100 or ":" not in slot_id:
        raise ValueError("Use a valid schedule slot ID.")
    name, when = slot_id.split(":", 1)
    if name not in JOB_NAMES:
        raise ValueError("Unknown scheduled job.")
    try:
        if name in DAILY_NAMES:
            if date.fromisoformat(when).isoformat() != when:
                raise ValueError
        else:
            moment = datetime.fromisoformat(when)
            if (moment.tzinfo is None or moment.utcoffset() != timezone.utc.utcoffset(None)
                    or (moment.isoformat() != when
                        and moment.isoformat(timespec="milliseconds") != when)):
                raise ValueError
    except (TypeError, ValueError):
        raise ValueError("Use a valid schedule slot ID.") from None
    return name


def _safe_note(value, maximum, name):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{name} must be text of at most {maximum} characters.")
    return value


class JobRunStore:
    """Claim once; complete and record activity in one database transaction.

    The operator must stop the old schedule owner before using this store for
    production jobs. A crash leaves a started claim rather than replaying a
    potentially successful external write.
    """

    def __init__(self, engine, *, enqueue_actionable=None, enqueue_routine=None):
        if enqueue_actionable is not None and not callable(enqueue_actionable):
            raise ValueError("Actionable notification enqueue must be callable.")
        if enqueue_routine is not None and not callable(enqueue_routine):
            raise ValueError("Routine notification enqueue must be callable.")
        self.engine = engine
        self._enqueue_actionable = enqueue_actionable
        self._enqueue_routine = enqueue_routine

    def _record_event(self, connection, **event):
        saved = record_activity(connection, **event)
        def enqueue_safely(callback):
            try:
                # A failed optional notification must not erase the durable
                # business outcome or its Activity event.
                with connection.begin_nested():
                    callback(connection, saved["id"])
            except Exception:
                record_activity(
                    connection, event_key=f"push-enqueue:{saved['id']}",
                    kind="notification", status="needs_review", severity="warning",
                    title="Device alert needs review",
                    summary="A device alert could not be queued. The saved job result is available in Activity.",
                    action_url="/activity",
                )
        if saved["status"] in {"failed", "needs_review"} and self._enqueue_actionable is not None:
            # This callback may insert durable push intents for an explicitly
            # selected owner. Keep it inside the same transaction as the run
            # outcome; it must not perform a network send here.
            enqueue_safely(self._enqueue_actionable)
        # The digest job's own quiet outcome is never pushed; the digest event is.
        if (saved["status"] in {"completed", "succeeded", "skipped"} and self._enqueue_routine is not None
                and event.get("kind") != "activity_digest"):
            # Routine notices are separately opted in by exact device IDs.
            # The callback must not infer consent from the owner's identity.
            enqueue_safely(self._enqueue_routine)
        return saved

    def claim_slot(self, slot_id):
        name = _slot_name(slot_id)
        with self.engine.begin() as connection:
            try:
                with connection.begin_nested():
                    connection.execute(app_job_runs.insert().values(
                        slot_id=slot_id, job_name=name, state="started",
                        claimed_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    ))
            except IntegrityError:
                if connection.execute(select(app_job_runs.c.slot_id).where(
                        app_job_runs.c.slot_id == slot_id)).first() is None:
                    raise
                return False
        return True

    def finish(self, outcome):
        name = _slot_name(outcome.slot_id)
        if outcome.job_name != name or outcome.status not in STATUSES:
            raise ValueError("Job outcome does not match its claimed slot.")
        started, finished = _utc(outcome.started_at), _utc(outcome.finished_at)
        if finished < started:
            raise ValueError("Job finish precedes its start.")
        summary = _safe_note(outcome.summary, 240, "summary")
        detail = _safe_note(outcome.detail, 2000, "detail")
        error_type = _safe_note(outcome.error_type, 100, "error_type")
        if outcome.status != "failed" and error_type is not None:
            raise ValueError("Only failed jobs may record an exception class.")
        values = dict(state="finished", finished_at=finished, status=outcome.status,
                      summary=summary, detail=detail, error_type=error_type)
        event = dict(
            event_key=f"job:{outcome.slot_id}", kind=name, status=outcome.status,
            severity="error" if outcome.status == "failed" else
                     "warning" if outcome.status == "needs_review" else "info",
            title=f"{TITLES[name]} {outcome.status.replace('_', ' ')}",
            summary=summary or (f"Job failed ({error_type})." if error_type else
                                f"{TITLES[name]} {outcome.status.replace('_', ' ')}."),
            detail=detail, action_url="/activity",
        )
        with self.engine.begin() as connection:
            row = connection.execute(select(app_job_runs).where(
                app_job_runs.c.slot_id == outcome.slot_id)).mappings().first()
            if row is None:
                raise ValueError("Job slot was not claimed.")
            if row["state"] == "finished":
                if any(row[key] != value for key, value in values.items()):
                    raise ValueError("Job outcome conflicts with the recorded result.")
            elif row["state"] == "started":
                connection.execute(update(app_job_runs).where(
                    app_job_runs.c.slot_id == outcome.slot_id).values(**values))
            else:
                raise ValueError("Unknown job slot state.")
            self._record_event(connection, **event)

    def unresolved(self):
        """Report claims requiring human reconciliation after a stopped owner."""
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(app_job_runs).where(
                app_job_runs.c.state == "started").order_by(app_job_runs.c.claimed_at)
            ).mappings().all()]

    def last_claimed_at(self, job_name):
        """Return the latest saved claim, including failed or uncertain polls.

        A restart never blindly repeats a StockX order read/write because its
        last claim was interrupted before an outcome could be saved.
        """
        if job_name not in JOB_NAMES:
            raise ValueError("Unknown scheduled job.")
        with self.engine.connect() as connection:
            raw = connection.execute(select(app_job_runs.c.claimed_at).where(
                app_job_runs.c.job_name == job_name,
            ).order_by(app_job_runs.c.claimed_at.desc()).limit(1)).scalar_one_or_none()
        if raw is None:
            return None
        try:
            moment = datetime.fromisoformat(raw)
            if moment.tzinfo is None or moment.utcoffset() is None:
                raise ValueError
            return moment.astimezone(timezone.utc)
        except (TypeError, ValueError):
            raise ValueError("Stored scheduled claim time is invalid.") from None

    def mark_unresolved_for_review(self, *, owner_stopped: bool):
        """Surface crashed/ambiguous claims without replaying their external work.

        Call only after the former schedule owner is confirmed stopped. The
        operator must inspect the downstream systems before deciding whether
        a missed or ambiguous run may be retried.
        """
        if owner_stopped is not True:
            raise ValueError("Confirm the former schedule owner is stopped before recovery.")
        finished = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        rows = []
        with self.engine.begin() as connection:
            pending = connection.execute(select(app_job_runs).where(
                app_job_runs.c.state == "started").order_by(app_job_runs.c.claimed_at)
            ).mappings().all()
            for row in pending:
                name, slot_id = row["job_name"], row["slot_id"]
                if _slot_name(slot_id) != name:
                    raise ValueError("Stored job slot identity is inconsistent.")
                summary = "Job stopped without a recorded outcome. Check external systems before retrying."
                connection.execute(update(app_job_runs).where(
                    app_job_runs.c.slot_id == slot_id,
                    app_job_runs.c.state == "started",
                ).values(state="finished", finished_at=finished, status="needs_review",
                         summary=summary, detail=None, error_type=None))
                self._record_event(connection, event_key=f"job:{slot_id}", kind=name,
                                status="needs_review", severity="warning",
                                title=f"{TITLES[name]} needs review", summary=summary,
                                action_url="/activity")
                rows.append(slot_id)
        return rows
