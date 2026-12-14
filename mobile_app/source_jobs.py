"""Bounded, read-only phone entry points for the existing source scanners."""

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import threading
import math
from uuid import uuid4

from mobile_app.feed_sync import load_local_feed_scan_with_id


DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SNAPSHOT_PATH = DATA_DIR / "catalogue_snapshot.json"
NEW_PRODUCTS_PATH = DATA_DIR / "new_products.json"


def _json_values(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, list):
        return [_json_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_values(item) for key, item in value.items()}
    return value


class SourceScanJobs:
    """One active scan per source, with optional injected durable history."""

    def __init__(self, *, launch_runner=None, brand_runner=None, feed_reader=None,
                 feed_snapshot: Path = SNAPSHOT_PATH, feed_changes: Path = NEW_PRODUCTS_PATH,
                 history=None):
        self.launch_runner = launch_runner
        self.brand_runner = brand_runner
        self.feed_reader = feed_reader
        self.feed_snapshot = Path(feed_snapshot)
        self.feed_changes = Path(feed_changes)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="phone-source")
        self.lock = threading.Lock()
        self.jobs = {}
        self.completed = {}
        self.history = history
        self._futures = set()
        self._closed = False

    def feed(self):
        if self.feed_reader is not None:
            try:
                result = self.feed_reader()
            except Exception:
                # Do not expose S3 authorization or object contents to clients.
                return {"source": "the_feed", "status": "unavailable", "items": [],
                        "message": "The latest FEED snapshot could not be read. Retry later."}
            if result is None:
                return {"source": "the_feed", "status": "unavailable", "items": [],
                        "message": "No completed FEED snapshot has been published for this app."}
            if isinstance(result, dict):
                items = result.get("items")
                published_at = result.get("published_at")
                stale = result.get("stale")
                if (not isinstance(items, list) or not isinstance(published_at, str)
                        or not isinstance(stale, bool)):
                    return {"source": "the_feed", "status": "unavailable", "items": [],
                            "message": "The latest FEED snapshot is invalid."}
                response = {"source": "the_feed", "status": "stale" if stale else "ready",
                            "items": _json_values(items), "published_at": published_at, "stale": stale}
                identity = result.get("snapshot_id")
                if isinstance(identity, str) and len(identity) == 64 and all(c in "0123456789abcdef" for c in identity):
                    response["snapshot_id"] = identity
                return response
            items = result
            if not isinstance(items, list):
                return {"source": "the_feed", "status": "unavailable", "items": [],
                        "message": "The latest FEED snapshot is invalid."}
            return {"source": "the_feed", "status": "ready", "items": _json_values(items)}
        if not self.feed_snapshot.is_file():
            return {"source": "the_feed", "status": "unavailable", "items": [],
                    "message": "No completed FEED scrape is available on this server. Run the existing home-PC worker first."}
        try:
            items, identity = load_local_feed_scan_with_id(self.feed_snapshot, self.feed_changes)
        except (OSError, ValueError, UnicodeError):
            return {"source": "the_feed", "status": "unavailable", "items": [],
                    "message": "The FEED files are incomplete or from different scrapes. Retry after the home-PC scrape finishes."}
        return {"source": "the_feed", "status": "ready", "items": _json_values(items), "snapshot_id": identity}

    def start(self, source, category=None):
        if source not in {"launch", "brand_catalogue"}:
            raise ValueError("Choose LAUNCH or Web Store.")
        if source == "launch" and category is not None:
            raise ValueError("LAUNCH does not use a category filter.")
        if source == "brand_catalogue" and category not in {None, "footwear", "apparel"}:
            raise ValueError("Choose footwear, apparel, or all Web Store products.")
        runner = self.launch_runner if source == "launch" else self.brand_runner
        if runner is None:
            raise ValueError("This source is not configured on this server.")
        with self.lock:
            if self._closed:
                raise RuntimeError("Source scans are stopping.")
            active = self.jobs.get(source)
            if active and active["status"] == "running":
                return self._public(active)
            record = {"id": uuid4().hex, "source": source, "status": "running",
                      "started_at": datetime.now(timezone.utc).isoformat(), "category": category,
                      "result": None, "message": None}
            if self.history is not None:
                try:
                    self.history.start(record)
                except ValueError:
                    raise
                except Exception:
                    raise ValueError("Source history could not save this scan. No scan was started.") from None
            self.jobs[source] = record
            self._futures = {future for future in self._futures if not future.done()}
            self._futures.add(self.pool.submit(self._run, record, runner))
            return self._public(record)

    def _run(self, record, runner):
        try:
            raw = runner() if record["source"] == "launch" else runner(record["category"])
            if record["source"] == "launch" and isinstance(raw, dict) and raw.get("source") == "launch":
                result = raw
            elif isinstance(raw, list) and all(isinstance(item, dict) for item in raw):
                result = {"source": record["source"], "items": raw, "profitability_available": False}
            elif record["source"] == "launch":
                from mobile_app.brand_scans import present_launch_results
                result = present_launch_results(raw)
            else:
                from mobile_app.brand_scans import present_brand_catalogue_scan
                result = present_brand_catalogue_scan(raw)
            with self.lock:
                if result.get("status") == "unavailable":
                    record.update(status="unavailable", result=None,
                                  message="StockX prices were unavailable for this scan. Check the last saved results.")
                else:
                    record.update(status="ready", result=_json_values(result))
                if self.history is not None:
                    record["result"] = self.history.finish(record)
                elif record["status"] == "ready":
                    self.completed[record["source"]] = self._public(record)
        except Exception:
            # Existing runners may include credentials in exception strings.
            with self.lock:
                record["status"] = "unavailable"
                record["message"] = "The source scan failed. Retry later."
                record["result"] = None
                if self.history is not None:
                    try:
                        self.history.finish(record)
                    except Exception:
                        record["message"] = "This scan could not save a completed result. Review it before retrying."

    @staticmethod
    def _public(record):
        return {key: record[key] for key in ("id", "source", "status", "started_at", "category", "result", "message")}

    def get(self, source, job_id):
        with self.lock:
            record = self.jobs.get(source)
            if record is None or record["id"] != job_id:
                if self.history is not None:
                    return self.history.get(source, job_id)
                saved = self.completed.get(source)
                return saved if saved and saved["id"] == job_id else None
            return self._public(record)

    def browse(self, source, *, after="", limit=20):
        if self.history is None:
            return {"jobs": [], "next_after": None, "durable": False,
                    "message": "Durable source history is not configured on this server."}
        result = self.history.browse(source, after=after, limit=limit)
        # Current work is running, while an unfinished claim after restart is
        # explicitly unavailable. History never silently retries a provider.
        with self.lock:
            active = self.jobs.get(source)
            if active and active["status"] == "running":
                for row in result["jobs"]:
                    if row["id"] == active["id"]:
                        row.update(status="running", message=None)
        return result

    def latest(self, source):
        """Open the last completed result even if a new scan is running or failed."""
        if self.history is not None:
            return self.history.latest(source)
        with self.lock:
            return self.completed.get(source)

    def rank_launch(self, job_id, budget_cad):
        """Re-rank a completed saved scan without running any source."""
        from mobile_app.launch_budget import rank_launch_result

        record = self.get("launch", job_id)
        if record is None:
            return None
        if record["status"] != "ready":
            raise ValueError("Wait for a completed LAUNCH scan before ranking.")
        result = record["result"]
        started_at = record["started_at"]
        return {**rank_launch_result(result, budget_cad), "job_id": job_id,
                "scan_started_at": started_at}

    def close(self, *, timeout=30):
        """Stop admission and wait for active saves before callers dispose the DB.

        A timed-out source may still be writing. Raise so the caller retains
        the engine until a later close succeeds or the process is terminated.
        """
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 60:
            raise ValueError("Source shutdown timeout must be 0 to 60 seconds.")
        with self.lock:
            self._closed = True
            futures = tuple(self._futures)
            self.pool.shutdown(wait=False, cancel_futures=True)
        _, unfinished = wait(futures, timeout=timeout)
        if unfinished:
            raise RuntimeError("Source scans did not finish before shutdown timeout.")
