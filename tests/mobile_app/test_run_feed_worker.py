"""Production factory for the home-PC FEED scan worker, with fakes only (no AWS, no scrape)."""

from types import SimpleNamespace

import pytest

from mobile_app.feed_trigger import FeedScanWorker
from scripts import run_feed_worker
from scripts.run_feed_worker import FeedWorkerConfigError, make_worker, main


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-request"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-result"
ACCOUNT = "123456789012"
ENV = {
    "PHONE_FEED_REQUEST_QUEUE_URL": REQUEST,
    "PHONE_FEED_RESULT_QUEUE_URL": RESULT,
    "INVENTORYIQ_FEED_TRIGGER_PROFILE": "feed-trigger",
    "INVENTORYIQ_FEED_UPLOADER_PROFILE": "feed-uploader",
}


class Session:
    def __init__(self, arn, calls=None):
        self.arn, self.calls = arn, calls if calls is not None else []

    def client(self, name, **_kwargs):
        self.calls.append(name)
        if name == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": ACCOUNT, "Arn": self.arn})
        return SimpleNamespace(name=name)


def _fakes():
    seen = {"client": [], "uploader": []}

    def client_factory(**kwargs):
        seen["client"].append(kwargs)
        return SimpleNamespace(name="sqs")

    def uploader_check(**kwargs):
        seen["uploader"].append(kwargs)

    return seen, client_factory, uploader_check


def _build(tmp_path, env=None, **kwargs):
    seen, client_factory, uploader_check = _fakes()
    worker = make_worker(directory=tmp_path / "feed", environment=ENV if env is None else env,
                         client_factory=client_factory, uploader_check=uploader_check,
                         publish=lambda: "a" * 32, scrape=lambda progress: {}, **kwargs)
    return worker, seen


def _no_aws(**_kwargs):
    pytest.fail("No AWS access")


def test_factory_builds_worker_from_env_with_verified_limited_identities(tmp_path):
    worker, seen = _build(tmp_path)
    assert isinstance(worker, FeedScanWorker)
    assert worker.request_url == REQUEST and worker.result_url == RESULT
    assert seen["client"] == [{"profile": "feed-trigger", "request_url": REQUEST, "result_url": RESULT}]
    assert seen["uploader"] == [{"profile": "feed-uploader", "account": ACCOUNT}]


def test_cli_profiles_override_env_and_bucket_must_match_account(tmp_path):
    _, seen = _build(tmp_path, profile="p1", uploader_profile="p2", bucket=f"inventory-iq-production-{ACCOUNT}")
    assert seen["client"][0]["profile"] == "p1" and seen["uploader"][0]["profile"] == "p2"
    with pytest.raises(FeedWorkerConfigError, match="bucket"):
        _build(tmp_path, bucket="someone-elses-bucket")


@pytest.mark.parametrize("drop,message", [
    ("PHONE_FEED_REQUEST_QUEUE_URL", "Set both"),
    ("PHONE_FEED_RESULT_QUEUE_URL", "Set both"),
    ("INVENTORYIQ_FEED_TRIGGER_PROFILE", "--profile"),
    ("INVENTORYIQ_FEED_UPLOADER_PROFILE", "--uploader-profile"),
])
def test_missing_settings_fail_before_any_aws_client(tmp_path, drop, message):
    env = {key: value for key, value in ENV.items() if key != drop}
    with pytest.raises(FeedWorkerConfigError, match=message):
        make_worker(directory=tmp_path, environment=env, client_factory=_no_aws, uploader_check=_no_aws)


def test_invalid_queues_and_shared_profile_are_refused(tmp_path):
    bad = {**ENV, "PHONE_FEED_RESULT_QUEUE_URL": REQUEST}
    with pytest.raises(FeedWorkerConfigError, match="distinct"):
        make_worker(directory=tmp_path, environment=bad, client_factory=_no_aws, uploader_check=_no_aws)
    same = {**ENV, "INVENTORYIQ_FEED_UPLOADER_PROFILE": "feed-trigger"}
    with pytest.raises(FeedWorkerConfigError, match="two different"):
        make_worker(directory=tmp_path, environment=same, client_factory=_no_aws, uploader_check=_no_aws)


def test_queue_client_requires_exact_trigger_worker_identity():
    calls = []
    good = f"arn:aws:iam::{ACCOUNT}:user/inventory-iq-feed-trigger-worker"
    client = run_feed_worker.create_queue_client(profile="x", request_url=REQUEST, result_url=RESULT,
                                                session_factory=lambda **_: Session(good, calls))
    assert client.name == "sqs" and calls == ["sts", "sqs"]
    for arn in (f"arn:aws:iam::{ACCOUNT}:root", f"arn:aws:iam::{ACCOUNT}:user/inventory-iq-catalogue-worker",
                f"arn:aws:iam::{ACCOUNT}:user/inventory-iq-feed-uploader"):
        with pytest.raises(FeedWorkerConfigError, match="dedicated"):
            run_feed_worker.create_queue_client(profile="x", request_url=REQUEST, result_url=RESULT,
                                               session_factory=lambda **_: Session(arn))


def test_uploader_check_requires_exact_uploader_identity_and_never_leaks_errors():
    good = f"arn:aws:iam::{ACCOUNT}:user/inventory-iq-feed-uploader"
    run_feed_worker.verify_uploader(profile="x", account=ACCOUNT, session_factory=lambda **_: Session(good))
    with pytest.raises(FeedWorkerConfigError, match="dedicated"):
        run_feed_worker.verify_uploader(profile="x", account=ACCOUNT,
                                       session_factory=lambda **_: Session(f"arn:aws:iam::{ACCOUNT}:root"))

    def explode(**_):
        raise RuntimeError("AKIASECRETKEY leaked")

    with pytest.raises(FeedWorkerConfigError) as raised:
        run_feed_worker.verify_uploader(profile="x", account=ACCOUNT, session_factory=explode)
    assert "AKIASECRETKEY" not in str(raised.value)


def test_default_publish_uses_uploader_profile_and_account_bucket(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr("scripts.publish_feed_snapshot.publish",
                        lambda directory, *, bucket, profile: seen.append((directory, bucket, profile)) or "b" * 32)
    _, client_factory, uploader_check = _fakes()
    worker = make_worker(directory=tmp_path, environment=ENV, client_factory=client_factory,
                         uploader_check=uploader_check, scrape=lambda progress: {})
    assert worker.publish() == "b" * 32
    assert seen == [(tmp_path.resolve(), f"inventory-iq-production-{ACCOUNT}", "feed-uploader")]


def test_cli_missing_config_exits_cleanly_without_scrape(tmp_path, capsys, monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(run_feed_worker, "local_scrape", lambda *_a, **_k: pytest.fail("No scrape"))
    assert main(["--run", "--directory", str(tmp_path / "feed"), "--env-file", str(tmp_path / "missing.env")]) == 2
    out = capsys.readouterr().out
    assert "Set both PHONE_FEED_REQUEST_QUEUE_URL" in out and "Nothing ran" in out


def test_cli_passes_profiles_to_factory(tmp_path):
    seen = {}

    class Stub:
        def poll_once(self):
            return "idle"

    def factory(**kwargs):
        seen.update(kwargs)
        return Stub()

    assert main(["--run", "--once", "--directory", str(tmp_path), "--profile", "a", "--uploader-profile", "b"],
                worker_factory=factory) == 0
    assert seen["profile"] == "a" and seen["uploader_profile"] == "b"
