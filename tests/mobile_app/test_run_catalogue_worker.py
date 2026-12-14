import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mobile_app.catalogue_bridge import CatalogueBridgeError, CatalogueWorker
from scripts import run_catalogue_worker


def test_legacy_profitability_checker_fails_closed():
    with pytest.raises(ValueError, match="unavailable"):
        run_catalogue_worker._legacy_check_unavailable(None)


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-request"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-result"


def _pair(directory):
    directory.mkdir()
    timestamp = "2026-11-15T10:00:00"
    (directory / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": timestamp,
        "products": {"https://ca.feed.store.example.test/test": {
            "product": "Sample shoe", "link": "https://ca.feed.store.example.test/test",
            "style_codes": ["STYLE-1"], "price": "CAD $100.00",
        }},
    }), encoding="utf-8")
    (directory / "new_products.json").write_text(json.dumps({
        "saved_at": timestamp, "new_products": {}, "price_changes": [],
    }), encoding="utf-8")


def test_default_command_has_no_file_or_aws_access(monkeypatch, capsys):
    monkeypatch.setattr(run_catalogue_worker, "preview", lambda *_args: pytest.fail("No file access"))
    monkeypatch.setattr(run_catalogue_worker, "make_worker", lambda **_kwargs: pytest.fail("No AWS access"))

    assert run_catalogue_worker.main([]) == 0
    assert "No files, browser, AWS or StockX accessed" in capsys.readouterr().out


def test_verify_local_only_reads_the_completed_pair(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "feed"
    _pair(directory)
    monkeypatch.setattr(run_catalogue_worker, "make_worker", lambda **_kwargs: pytest.fail("No AWS access"))

    assert run_catalogue_worker.main(["--verify-local", "--directory", str(directory)]) == 0
    assert "1 products" in capsys.readouterr().out


def test_missing_or_mixed_pair_fails_before_queue_client(tmp_path, monkeypatch):
    directory = tmp_path / "feed"
    _pair(directory)
    path = directory / "new_products.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    value["saved_at"] = "2026-11-15T10:20:00"
    path.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setenv("PHONE_CATALOGUE_REQUEST_QUEUE_URL", REQUEST)
    monkeypatch.setenv("PHONE_CATALOGUE_RESULT_QUEUE_URL", RESULT)
    with pytest.raises(ValueError, match="same completed scrape"):
        run_catalogue_worker.make_worker(directory=directory, profile="limited",
                                         client_factory=lambda **_kwargs: pytest.fail("No AWS access"))


def test_runner_requires_exact_limited_iam_identity_without_creating_keys():
    calls = []

    class Session:
        def __init__(self, arn):
            self.arn = arn

        def client(self, name, **kwargs):
            calls.append(name)
            if name == "sts":
                return SimpleNamespace(get_caller_identity=lambda: {
                    "Account": "123456789012", "Arn": self.arn,
                })
            return SimpleNamespace(name=name)

    expected = "arn:aws:iam::123456789012:user/inventory-iq-catalogue-worker"
    factory = lambda **_kwargs: Session(expected)
    client = run_catalogue_worker.create_queue_client(
        profile="limited", request_url=REQUEST, result_url=RESULT, session_factory=factory)
    assert client.name == "sqs" and calls == ["sts", "sqs"]
    with pytest.raises(CatalogueBridgeError, match="account root is refused"):
        run_catalogue_worker.create_queue_client(
            profile="root", request_url=REQUEST, result_url=RESULT,
            session_factory=lambda **_kwargs: Session("arn:aws:iam::123456789012:root"))


def test_make_worker_is_inert_until_it_receives_a_request(tmp_path, monkeypatch):
    directory = tmp_path / "feed"
    _pair(directory)
    settings = tmp_path / ".env"
    settings.write_text("", encoding="utf-8")
    monkeypatch.setenv("PHONE_CATALOGUE_REQUEST_QUEUE_URL", REQUEST)
    monkeypatch.setenv("PHONE_CATALOGUE_RESULT_QUEUE_URL", RESULT)
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "arn:aws:secretsmanager:ca-central-1:123456789012:secret:test")
    monkeypatch.setenv("STOCKX_API_KEY", "synthetic-test-key")
    fake_client = SimpleNamespace(receive_message=lambda **_kwargs: {})
    calls = []
    worker = run_catalogue_worker.make_worker(
        directory=directory, profile="limited", env_file=settings,
        client_factory=lambda **kwargs: calls.append(kwargs) or fake_client)

    assert isinstance(worker, CatalogueWorker)
    assert calls == [{"profile": "limited", "request_url": REQUEST, "result_url": RESULT}]
    assert worker.poll_once() == "idle"


def test_token_reads_use_the_dedicated_worker_profile(tmp_path, monkeypatch):
    from services import worker_tokens

    directory = tmp_path / "feed"
    _pair(directory)
    settings = tmp_path / ".env"
    settings.write_text("", encoding="utf-8")
    monkeypatch.setenv("PHONE_CATALOGUE_REQUEST_QUEUE_URL", REQUEST)
    monkeypatch.setenv("PHONE_CATALOGUE_RESULT_QUEUE_URL", RESULT)
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "arn:aws:secretsmanager:ca-central-1:123456789012:secret:test")
    monkeypatch.setenv("STOCKX_API_KEY", "synthetic-test-key")
    seen = []
    monkeypatch.setattr(worker_tokens, "login_credentials", lambda *, profile: seen.append(profile) or {})
    monkeypatch.setattr(worker_tokens, "read_aws_stockx_tokens", lambda *, credentials: credentials() or {
        "access_token": "synthetic", "refresh_token": "synthetic",
    })
    monkeypatch.setattr(worker_tokens, "use_shared_stockx_token", lambda *, read: read())
    worker = run_catalogue_worker.make_worker(
        directory=directory, profile="dedicated-catalogue", env_file=settings,
        client_factory=lambda **_kwargs: SimpleNamespace(receive_message=lambda **_opts: {}))

    assert seen == []
    worker.load_token()
    assert seen == ["dedicated-catalogue"]


def test_run_once_uses_injected_worker_only(tmp_path, capsys):
    calls = []
    worker = SimpleNamespace(poll_once=lambda: calls.append("polled") or "idle")
    assert run_catalogue_worker.main([
        "--run", "--once", "--directory", str(tmp_path), "--profile", "limited",
    ], worker_factory=lambda **kwargs: calls.append(kwargs) or worker) == 0
    assert calls[0]["profile"] == "limited" and calls[1] == "polled"
    assert "Catalogue worker started" in capsys.readouterr().out
