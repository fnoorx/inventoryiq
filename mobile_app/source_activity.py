"""Count-only Activity outcomes for saved LAUNCH and Web Store scans.

Inject ``record_source_outcome`` into an isolated or shared source-history
store. The history row and its Activity event then commit together; default
stores remain unchanged and no scanner or production job is activated here.
"""

from services.activity_events import record_activity


TITLES = {"launch": "LAUNCH", "brand_catalogue": "Web Store"}


def prepared_shared_source_history(engine):
    """Return an explicit shared-history/Activity pair for a reviewed caller.

    The normal business factory does not call this helper. The database must
    already have both tables and be deliberately supplied by the caller.
    """
    from mobile_app.source_history import PostgresSourceHistory

    return PostgresSourceHistory(
        engine, scope="shared_backend", activity_recorder=record_source_outcome,
    )


def record_source_outcome(connection, record, result):
    source = record["source"]
    if source not in TITLES or record["status"] not in {"ready", "unavailable"}:
        raise ValueError("Use a completed known source scan.")
    if record["status"] == "unavailable":
        status, severity = "failed", "error"
        summary = f"{TITLES[source]} scan failed. Open Research before retrying."
    else:
        if not isinstance(result, dict) or result.get("source") != source:
            raise ValueError("Use the saved sanitized scan result.")
        rows = result.get("candidates", result.get("items"))
        omitted = result.get("truncated_count")
        if (not isinstance(rows, list) or type(omitted) is not int or omitted < 0):
            raise ValueError("Use the saved bounded scan result.")
        status, severity = "completed", "warning" if omitted else "info"
        summary = f"{TITLES[source]} scan completed with {len(rows)} saved products."
        if omitted:
            summary += " Additional results were excluded; review the partial scan."
    return record_activity(
        connection, event_key=f"source:{record['id']}", kind=source,
        status=status, severity=severity, title=f"{TITLES[source]} scan {status}",
        summary=summary, action_url="/research",
    )
