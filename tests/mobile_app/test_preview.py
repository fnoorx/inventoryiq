import hashlib
import io
from types import SimpleNamespace

import pytest

from mobile_app import preview


def test_tunnel_only_exposes_loopback_and_has_no_password_in_command():
    command = preview.protected_tunnel_command("cloudflared.exe", 8765)
    assert command == ["cloudflared.exe", "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8765"]


@pytest.mark.parametrize("line, expected", [
    ("| https://quiet-phone-lab.trycloudflare.com |", "https://quiet-phone-lab.trycloudflare.com"),
    ("https://quiet-phone-lab.trycloudflare.com.evil.invalid", None),
    ("http://quiet-phone-lab.trycloudflare.com", None),
    ("https://example.com", None),
    ("https://trycloudflare.com", None),
])
def test_only_cloudflare_preview_urls_are_printed(line, expected):
    assert preview.preview_url(line) == expected


def test_random_password_is_saved_locally_and_reused(tmp_path):
    password = preview.load_password(tmp_path)
    assert len(password) == 6 and password.isascii() and password.isdigit()
    assert preview.load_password(tmp_path) == password


def test_isolated_preview_copy_has_one_process_owner(tmp_path):
    lock = tmp_path / "preview-owner.lock"
    with preview.preview_owner_lock(lock):
        with pytest.raises(RuntimeError, match="already owns"):
            with preview.preview_owner_lock(lock):
                pass
    with preview.preview_owner_lock(lock):
        assert lock.is_file()


def test_existing_feed_snapshot_directory_is_read_from_local_config(tmp_path):
    config = tmp_path / "feed-snapshot-dir.txt"
    source = tmp_path / "existing-data"
    config.write_text(str(source), encoding="utf-8")
    assert preview.feed_snapshot_directory(config) == source
    config.write_text(" ", encoding="utf-8")
    with pytest.raises(ValueError, match="blank"):
        preview.feed_snapshot_directory(config)


def test_invalid_existing_password_is_not_replaced(tmp_path):
    path = tmp_path / "preview-password.txt"
    path.write_text("invalid", encoding="utf-8")
    with pytest.raises(ValueError):
        preview.load_password(tmp_path)
    assert path.read_text(encoding="utf-8") == "invalid"


def windows(monkeypatch):
    monkeypatch.setattr(preview.platform, "system", lambda: "Windows")
    monkeypatch.setattr(preview.platform, "machine", lambda: "AMD64")


def test_download_is_verified_before_writing_and_reused_without_network(monkeypatch, tmp_path):
    windows(monkeypatch)
    payload = b"synthetic executable fixture, never executed"
    monkeypatch.setattr(preview, "CLOUDFLARED_SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(preview.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(payload))
    target = preview.ensure_cloudflared(tmp_path)
    assert target.read_bytes() == payload
    monkeypatch.setattr(preview.urllib.request, "urlopen", lambda *args, **kwargs: pytest.fail("existing verified helper must not download"))
    assert preview.ensure_cloudflared(tmp_path) == target


def test_bad_download_never_reaches_disk(monkeypatch, tmp_path):
    windows(monkeypatch)
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(preview.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(b"tampered"))
    with pytest.raises(RuntimeError, match="download checksum mismatch"):
        preview.ensure_cloudflared(tmp_path)
    assert set(tmp_path.iterdir()) == before


def test_tampered_existing_helper_is_not_executed_or_overwritten(monkeypatch, tmp_path):
    windows(monkeypatch)
    target = tmp_path / f"cloudflared-{preview.CLOUDFLARED_VERSION}.exe"
    target.write_bytes(b"other file")
    with pytest.raises(RuntimeError, match="not executed or overwritten"):
        preview.ensure_cloudflared(tmp_path)
    assert target.read_bytes() == b"other file"


def test_both_processes_stop_when_tunnel_start_fails(monkeypatch):
    calls = []
    server = SimpleNamespace(
        server_port=8765, serve_forever=lambda: None,
        shutdown=lambda: calls.append("shutdown"), server_close=lambda: calls.append("close"),
    )
    monkeypatch.setattr(preview, "make_server", lambda host, port, app, **kwargs: server)

    def fail(*args, **kwargs):
        raise OSError("synthetic startup failure")

    monkeypatch.setattr(preview.subprocess, "Popen", fail)
    with pytest.raises(OSError, match="synthetic startup failure"):
        preview.run_preview("cloudflared.exe", "654321")
    assert calls == ["shutdown", "close"]


def test_ctrl_c_terminates_tunnel_and_server(monkeypatch):
    calls = []
    server = SimpleNamespace(
        server_port=8765, serve_forever=lambda: None,
        shutdown=lambda: calls.append("shutdown"), server_close=lambda: calls.append("close"),
    )

    class InterruptedQueue:
        def get(self, **kwargs):
            raise KeyboardInterrupt
        def put(self, value):
            pass

    tunnel = SimpleNamespace(
        stdout=[], poll=lambda: None,
        terminate=lambda: calls.append("terminate"), wait=lambda **kwargs: calls.append("wait"),
    )
    monkeypatch.setattr(preview, "make_server", lambda *args, **kwargs: server)
    monkeypatch.setattr(preview.subprocess, "Popen", lambda *args, **kwargs: tunnel)
    monkeypatch.setattr(preview.queue, "Queue", InterruptedQueue)
    preview.run_preview("cloudflared.exe", "654321")
    assert calls == ["terminate", "wait", "shutdown", "close"]


def test_password_gate_is_installed_before_server_or_tunnel_start(monkeypatch):
    monkeypatch.setattr(preview, "protect_preview", lambda *args: (_ for _ in ()).throw(RuntimeError("gate failed")))
    monkeypatch.setattr(preview, "make_server", lambda *args, **kwargs: pytest.fail("server must not start"))
    monkeypatch.setattr(preview.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("tunnel must not start"))
    with pytest.raises(RuntimeError, match="gate failed"):
        preview.run_preview("cloudflared.exe", "654321")
