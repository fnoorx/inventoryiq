from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from mobile_app.catalogue_bridge import CatalogueBridgeError, request_message, result_message
from mobile_app.catalogue_journal import CatalogueJournal


def test_restart_replays_exact_saved_result_without_another_claim(tmp_path):
    now = datetime.now(timezone.utc)
    request = request_message(uuid4().hex, "STYLE-1", "20", now=now)
    journal = CatalogueJournal(tmp_path)
    assert journal.claim(request, now=now) is None
    result = result_message(request, status="completed", now=now)
    saved = journal.finish(request, result, now=now)
    assert CatalogueJournal(tmp_path).claim(request, now=now) == saved


def test_interrupted_claim_stays_unavailable_even_when_old_worker_finishes(tmp_path):
    now = datetime.now(timezone.utc)
    request = request_message(uuid4().hex, "STYLE-1", "20", now=now)
    old = CatalogueJournal(tmp_path)
    assert old.claim(request, now=now) is None
    restarted = CatalogueJournal(tmp_path)
    uncertain = restarted.claim(request, now=now)
    assert json.loads(uncertain)["status"] == "unavailable"
    assert old.finish(request, result_message(request, status="completed", now=now), now=now) == uncertain


def test_reused_identity_and_partial_journal_fail_closed(tmp_path):
    now = datetime.now(timezone.utc)
    request = request_message(uuid4().hex, "STYLE-1", "20", now=now)
    journal = CatalogueJournal(tmp_path)
    journal.claim(request, now=now)
    changed = {**request, "style_code": "OTHER"}
    with pytest.raises(CatalogueBridgeError, match="needs review"):
        journal.claim(changed, now=now)
    (tmp_path / (request["request_id"] + ".result.json")).write_text("{", encoding="utf-8")
    with pytest.raises(CatalogueBridgeError, match="needs review"):
        journal.claim(request, now=now)


def test_stale_result_is_never_represented_as_fresh(tmp_path):
    now = datetime.now(timezone.utc)
    request = request_message(uuid4().hex, "STYLE-1", "20", now=now)
    journal = CatalogueJournal(tmp_path)
    journal.claim(request, now=now)
    journal.finish(request, result_message(request, status="completed", now=now), now=now)
    with pytest.raises(CatalogueBridgeError):
        journal.claim(request, now=now + timedelta(hours=2))
