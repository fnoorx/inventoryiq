import pytest
import requests

from mobile_app.rehearsal import RehearsalWorld
from mobile_app.rehearsal_fakes import RehearsalWorkbook
from services.stockx_market_history import MarketHistoryError


def test_real_catalog_mode_does_not_use_the_sample_catalog_or_sample_market(tmp_path):
    book = RehearsalWorkbook.create(tmp_path / 'sheet.json', sales_rows=[['Inventory ID']],
                                    other_rows=[['Style Code']], hold_rows=[['Style Code']])
    world = RehearsalWorld(workbook=book, live_catalog=True, feed_offline=True)
    try:
        catalog, style_catalog, market_factory = world.catalogs_and_market()
        assert catalog.get is requests.get and style_catalog.get is requests.get
        # A real catalog identity must never inherit an invented Seller View.
        with pytest.raises(MarketHistoryError, match='catalog match is real'):
            market_factory().lookup({'product_id': 'a1000000-0000-4000-8000-000000000001',
                'variant_id': 'b1000000-0000-4000-8000-000000000001', 'variant_value': '10'}, 'product')
        assert world.live_reads is False and world.pc is None
    finally:
        world.close()


def test_chrome_reader_is_opened_and_used_without_orca(monkeypatch, tmp_path):
    from mobile_app import stockx_extension_bridge
    calls = []
    class Browser:
        def __init__(self, *, extension_id):
            calls.append(("init", extension_id))
        def open(self):
            calls.append("open")
        def close(self):
            calls.append("close")
    monkeypatch.setattr(stockx_extension_bridge, "ExtensionStockxBrowser", Browser)
    book = RehearsalWorkbook.create(tmp_path / "sheet.json", sales_rows=[["Inventory ID"]],
                                    other_rows=[["Style Code"]], hold_rows=[["Style Code"]])
    world = RehearsalWorld(workbook=book, live_catalog=True, feed_offline=True,
                           chrome_extension_id="a" * 32)
    try:
        _, _, factory = world.catalogs_and_market()
        assert factory().browser is world.chrome_browser
        assert world.live_reads is False
        assert calls == [("init", "a" * 32), "open"]
    finally:
        world.close()
    assert calls[-1] == "close"


@pytest.mark.parametrize("options", [
    {"chrome_extension_id": "a" * 32},
    {"chrome_extension_id": "a" * 32, "live_catalog": True, "live_reads": True},
])
def test_chrome_reader_rejects_synthetic_or_orca_modes(options):
    from mobile_app.rehearsal import RehearsalRefused
    with pytest.raises(RehearsalRefused):
        RehearsalWorld(workbook=None, **options)


def test_cli_rejects_invalid_extension_and_missing_live_catalog(monkeypatch):
    from mobile_app.rehearsal import main
    # main() disables .env loading for the whole process; undo it after the test.
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "0")  # registers the undo
    for args in (["--live-catalog", "--chrome-extension-id", "invalid"],
                 ["--chrome-extension-id", "a" * 32],
                 ["--directory", "ignored", "--live-reads", "--chrome-extension-id", "a" * 32]):
        with pytest.raises(SystemExit) as error:
            main(args)
        assert error.value.code == 2
