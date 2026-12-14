import json
from types import SimpleNamespace

import pytest

import scripts.publish_feed_snapshot as uploader
from scripts.publish_feed_snapshot import preview, publish


def test_uploader_dry_run_reads_sanitized_pair_without_aws(tmp_path):
    (tmp_path / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": "2026-11-02T12:00:00", "products": {
            "one": {"product": "Shoe", "link": "https://ca.feed.store.example.test/shoe", "price": "$20"}
        }}), encoding="utf-8")
    (tmp_path / "new_products.json").write_text(json.dumps({
        "saved_at": "2026-11-02T12:00:01", "new_products": {}, "price_changes": []
    }), encoding="utf-8")
    assert preview(tmp_path)["products"] == 1


def test_uploader_refuses_account_root_before_s3_write(monkeypatch, tmp_path):
    import boto3

    calls = []
    class FakeSts:
        def get_caller_identity(self):
            return {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:root"}
    class FakeSession:
        def client(self, service, **kwargs):
            calls.append(service)
            assert service == "sts"
            return FakeSts()
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: FakeSession())
    with pytest.raises(ValueError, match="not the account root"):
        publish(tmp_path, bucket="inventory-iq-production-123456789012", profile="synthetic")
    assert calls == ["sts"]


@pytest.mark.parametrize("identity", [
    {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/administrator"},
    {"Account": "999999999999", "Arn": "arn:aws:iam::999999999999:user/inventory-iq-home-worker"},
])
def test_uploader_requires_exact_feed_uploader_arn_and_bucket_account(monkeypatch, tmp_path, identity):
    import boto3
    calls = []
    class FakeSession:
        def client(self, service, **kwargs):
            calls.append(service)
            return SimpleNamespace(get_caller_identity=lambda: identity)
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: FakeSession())

    with pytest.raises(ValueError, match="inventory-iq-feed-uploader"):
        publish(tmp_path, bucket="inventory-iq-production-123456789012", profile="synthetic")
    assert calls == ["sts"]


def test_uploader_uses_named_sdk_profile_and_exact_worker_before_s3(monkeypatch, tmp_path):
    import boto3
    from services import worker_tokens

    monkeypatch.setattr(worker_tokens, "login_credentials", lambda **kwargs: pytest.fail("credentials must not be exported"))
    calls, session_args, publish_args = [], [], []
    identity = {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/inventory-iq-feed-uploader"}
    s3_client = object()
    class FakeSession:
        def client(self, service, **kwargs):
            calls.append((service, kwargs))
            return SimpleNamespace(get_caller_identity=lambda: identity) if service == "sts" else s3_client
    def make_session(**kwargs):
        session_args.append(kwargs)
        return FakeSession()
    monkeypatch.setattr(boto3, "Session", make_session)
    monkeypatch.setattr(uploader, "publish_feed_snapshot", lambda snapshot, changes, **kwargs:
                        publish_args.append((snapshot, changes, kwargs)) or "version-123")

    result = publish(tmp_path, bucket="inventory-iq-production-123456789012", profile="feed-worker")

    assert result == "version-123"
    assert session_args == [{"profile_name": "feed-worker", "region_name": "ca-central-1"}]
    assert [service for service, _ in calls] == ["sts", "s3"]
    assert publish_args == [(tmp_path / "catalogue_snapshot.json", tmp_path / "new_products.json",
                             {"s3_client": s3_client, "bucket": "inventory-iq-production-123456789012"})]


def test_default_command_dry_run_never_creates_aws_session(monkeypatch, tmp_path, capsys):
    import boto3
    import sys

    (tmp_path / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": "2026-11-02T12:00:00", "products": {}
    }), encoding="utf-8")
    (tmp_path / "new_products.json").write_text(json.dumps({
        "saved_at": "2026-11-02T12:00:01", "new_products": {}, "price_changes": []
    }), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["publish_feed_snapshot", "--directory", str(tmp_path)])
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: pytest.fail("dry-run must not open AWS session"))

    uploader.main()

    assert "Dry run only" in capsys.readouterr().out
