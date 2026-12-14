"""Copied-data push is an explicit protected-phone option, with no test sends."""
from types import SimpleNamespace

import pytest

from mobile_app import rehearsal


@pytest.mark.parametrize("arguments", [
    ["--push-alerts"],
    ["--push-alerts", "--phone"],
    ["--push-alerts", "--directory", "copy"],
    ["--push-alerts", "--directory", "copy", "--phone", "--scheduled-jobs"],
    ["--push-alerts", "--directory", "copy", "--phone", "--run-job", "stockx_orders"],
    ["--push-alerts", "--directory", "copy", "--phone", "--approve-active-schedule"],
])
def test_push_requires_protected_copy_without_jobs(arguments, monkeypatch):
    # main intentionally disables .env loading for the serving process.
    # These refused-CLI checks must restore that process-wide flag.
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "0")
    with pytest.raises(SystemExit) as error:
        rehearsal.main(arguments)
    assert error.value.code == 2


def test_copy_key_and_contact_are_local_and_runtime_uses_same_engine(tmp_path, monkeypatch, capsys):
    from mobile_app import local_push, registered_push_runtime, web_push

    copy = tmp_path / "copy"
    copy.mkdir()
    monkeypatch.setattr(rehearsal, "LOCAL_DIR", tmp_path)
    url = rehearsal.rehearsal_url(rehearsal.DEFAULT_DATABASE_URL)
    with pytest.raises(rehearsal.RehearsalRefused, match="contact is missing"):
        rehearsal.copied_push_options(copy, url)
    (tmp_path / "push-contact.txt").write_text("mailto:owner@example.test", encoding="utf-8")
    actual_pair = local_push._key_pair
    pairs = []
    def track_key(directory):
        pair = actual_pair(directory)
        pairs.append(pair)
        return pair
    monkeypatch.setattr(local_push, "_key_pair", track_key)
    senders = []
    monkeypatch.setattr(web_push, "WebPushSender", lambda **kwargs: senders.append(kwargs) or object())
    monkeypatch.setattr(registered_push_runtime, "RegisteredDevicePushRuntime", lambda **kwargs: kwargs)
    first = rehearsal.copied_push_options(copy, url)
    second = rehearsal.copied_push_options(copy, url)
    assert pairs[0] == pairs[1]
    assert first["push_config"].enabled and first["push_config"].public_key == pairs[0][1]
    assert second["push_config"].public_key == first["push_config"].public_key
    assert (copy / "preview-vapid-private.pem").is_file()
    engine = SimpleNamespace(url=url)
    runtime = first["create_push_runtime_fn"](SimpleNamespace(engine=engine))
    assert runtime["engine"] is engine and runtime["previous_dispatcher_stopped"] is True
    other = rehearsal.rehearsal_url(rehearsal.DEFAULT_DATABASE_URL.replace("inventoryiq_rehearsal", "other_rehearsal"))
    with pytest.raises(rehearsal.RehearsalRefused):
        first["create_push_runtime_fn"](SimpleNamespace(engine=SimpleNamespace(url=other)))
    assert senders[0]["contact"] == "mailto:owner@example.test" and "send" not in senders[0]
    output = capsys.readouterr()
    assert pairs[0][0] not in output.out + output.err


def test_serve_passes_push_options_to_runner_without_sending(monkeypatch):
    from mobile_app import runner
    seen = {}
    monkeypatch.setattr(runner, "run", lambda *args, **kwargs: seen.update(kwargs))
    world = SimpleNamespace(job_services=lambda: object(), factories=lambda **_: {}, close=lambda: None)
    push_options = {"push_config": object(), "create_push_runtime_fn": lambda _: None}
    rehearsal.serve(object(), object(), world, push_options=push_options)
    assert all(seen[key] is value for key, value in push_options.items())
