import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts import run_catalogue_local


def _snapshot(directory):
    directory.mkdir()
    (directory / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": "2026-11-14T12:00:00",
        "products": {
            "https://example.test/shoe": {
                "product": "Sample shoe", "link": "https://example.test/shoe",
                "style_codes": ["STYLE-1"], "price": "CAD $125.00",
            },
        },
    }), encoding="utf-8")
    (directory / "new_products.json").write_text(json.dumps({
        "saved_at": "2026-11-14T12:00:00", "new_products": {}, "price_changes": [],
    }), encoding="utf-8")


def test_default_cli_only_previews_saved_local_pair(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(run_catalogue_local, "run_feed", lambda directory, **kwargs: (
        calls.append((directory, kwargs)) or
        {"products": 1, "new": 0, "price_changes": 0}
    ))
    monkeypatch.setattr(run_catalogue_local, "check_saved_catalogue",
                        lambda *args, **kwargs: pytest.fail("No StockX check on default path"))

    assert run_catalogue_local.main(["--directory", str(tmp_path)]) == 0
    assert calls == [(tmp_path, {"scrape": False, "env_file": None})]
    assert "Dry run only" in capsys.readouterr().out


def test_check_uses_saved_snapshot_and_borrowed_token(tmp_path):
    directory = tmp_path / "feed"
    _snapshot(directory)
    calls = []
    result = SimpleNamespace(scanned_style_codes=1)

    def check(discount, *, products):
        calls.append((discount, products))
        return result

    actual = run_catalogue_local.check_saved_catalogue(
        directory, "12.5", load_token=lambda: calls.append("token"), check=check,
    )

    assert actual is result
    assert calls[0] == "token"
    assert calls[1][0] == 12.5
    assert calls[1][1] == [{
        "product": "Sample shoe", "link": "https://example.test/shoe",
        "style_codes": ["STYLE-1"], "price": "CAD $125.00",
    }]


@pytest.mark.parametrize("discount", ["N/A", "NaN", "Infinity", "-1", "100"])
def test_invalid_discount_never_reads_a_token(tmp_path, discount):
    with pytest.raises(ValueError, match="Discount must"):
        run_catalogue_local.check_saved_catalogue(
            tmp_path, discount, load_token=lambda: pytest.fail("No AWS read"),
        )


def test_missing_snapshot_never_reads_a_token(tmp_path):
    with pytest.raises(ValueError, match="snapshot pair is missing"):
        run_catalogue_local.check_saved_catalogue(
            tmp_path, "0", load_token=lambda: pytest.fail("No AWS read"),
        )


def test_mixed_snapshot_pair_never_reads_a_token(tmp_path):
    directory = tmp_path / "feed"
    _snapshot(directory)
    changes = directory / "new_products.json"
    payload = json.loads(changes.read_text(encoding="utf-8"))
    payload["saved_at"] = "2026-11-14T12:10:00"
    changes.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="same completed scrape"):
        run_catalogue_local.check_saved_catalogue(
            directory, "0", load_token=lambda: pytest.fail("No AWS read"),
        )


def test_check_cli_outputs_candidates_without_guessing_missing_values(monkeypatch, tmp_path, capsys):
    result = SimpleNamespace(
        scanned_style_codes=2, discount_percent=0.0,
        candidates=[SimpleNamespace(style_code="STYLE-1", product="Sample shoe",
                                    best_size="9W", estimated_profit=35.25)],
        unresolved_style_codes=["STYLE-2"], stockx_error_style_codes=[],
    )
    monkeypatch.setattr(run_catalogue_local, "check_saved_catalogue", lambda *args, **kwargs: result)
    monkeypatch.setattr(run_catalogue_local, "run_feed",
                        lambda *args, **kwargs: pytest.fail("Check must not scrape"))

    assert run_catalogue_local.main(["--directory", str(tmp_path), "--check"]) == 0
    output = capsys.readouterr().out
    assert "1 profitable candidates" in output
    assert "estimated profit CAD 35.25" in output
    assert "1 unresolved" in output
    assert "No listing, AWS object or inventory write" in output


def test_discount_requires_explicit_check(tmp_path):
    with pytest.raises(SystemExit, match="2"):
        run_catalogue_local.main(["--directory", str(tmp_path), "--discount", "20"])


def test_discount_is_decimal_and_finite():
    assert run_catalogue_local._discount("12.50") == Decimal("12.50")
