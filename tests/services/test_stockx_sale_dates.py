from datetime import date

from services.inventory_repository import FieldChange, InventoryRepository
from services.stockx_sale_dates import fix_sale_dates
from tests.services.test_stockx_history_link import FakeReader, order
from tests.services.test_stockx_order_sheet_sync import add_unit, sheet_from


def sold_unit(repository, number, order_number, sale_date):
    inventory_id = add_unit(repository, number, "Sold", bought="09/01/2026")
    unit = repository.get(inventory_id)
    repository.apply_field_changes(
        {
            inventory_id: [
                FieldChange("order_number", None, order_number),
                FieldChange("sale_date", None, sale_date),
            ]
        },
        source="test",
    )
    assert unit.status == "Sold"
    return inventory_id


def run(repository, orders, *, apply=False, sheet=None):
    return fix_sale_dates(
        apply=apply,
        reader=FakeReader(history=orders),
        sheet=sheet,
        repository=repository,
        today=date(2026, 10, 12),
    )


def test_an_evening_sale_moves_back_to_its_toronto_date(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    # 01:30 UTC on Oct 2 is 21:30 on Oct 1 in Toronto; it was recorded as Oct 2.
    evening = sold_unit(repository, 1, "02-EVE", "10/02/2026")
    daytime = sold_unit(repository, 2, "02-DAY", "10/02/2026")
    orders = [order("02-EVE", created="2026-10-02T01:30:00Z"), order("02-DAY", created="2026-10-02T15:00:00Z")]

    preview = run(repository, orders)

    assert [(e["inventory_id"], e["old"], e["new"]) for e in preview.changes] == [(evening, "10/02/2026", "10/01/2026")]
    assert preview.already_right == 1
    assert repository.get(evening).sale_date == "10/02/2026"

    sheet = sheet_from(repository)
    result = run(repository, orders, apply=True, sheet=sheet)

    assert result.applied and repository.get(evening).sale_date == "10/01/2026"
    assert repository.get(daytime).sale_date == "10/02/2026"
    assert sheet.cell(evening, "Sale Date") == "10/01/2026"
    assert repository.get(evening).sheet_pending_fields is None
    assert run(repository, orders).changes == []


def test_more_than_a_day_off_or_a_missing_order_is_reported_not_changed(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    far = sold_unit(repository, 1, "02-FAR", "10/05/2026")
    gone = sold_unit(repository, 2, "02-GONE", "10/02/2026")

    result = run(repository, [order("02-FAR", created="2026-10-02T15:00:00Z")], apply=True, sheet=sheet_from(repository))

    assert [e["inventory_id"] for e in result.too_far] == [far]
    assert [e["inventory_id"] for e in result.missing_orders] == [gone]
    assert repository.get(far).sale_date == "10/05/2026" and result.changes == []


def test_only_changes_the_listed_units_and_reports_the_rest(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    back = sold_unit(repository, 1, "02-BACK", "10/02/2026")
    forward = sold_unit(repository, 2, "02-FWD", "10/01/2026")
    orders = [order("02-BACK", created="2026-10-02T01:30:00Z"), order("02-FWD", created="2026-10-02T15:00:00Z")]

    result = fix_sale_dates(
        apply=True,
        reader=FakeReader(history=orders),
        sheet=sheet_from(repository),
        repository=repository,
        today=date(2026, 10, 12),
        only={back},
    )

    assert [e["inventory_id"] for e in result.changes] == [back]
    assert [e["inventory_id"] for e in result.left_out] == [forward]
    assert repository.get(back).sale_date == "10/01/2026"
    assert repository.get(forward).sale_date == "10/01/2026"


def test_units_that_are_not_sold_or_have_no_order_are_left_alone(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")

    result = run(repository, [order("02-X", created="2026-10-02T01:30:00Z")])

    assert result.changes == [] and result.missing_orders == [] and result.already_right == 0


def test_the_one_off_job_uses_the_bot_token_and_never_refreshes_it(monkeypatch):
    import pytest
    from scripts import fix_sale_dates as job
    from utils import stockx_api

    monkeypatch.setattr(stockx_api, "token_store", {"access_token": None, "refresh_token": None, "expires_at": None})
    monkeypatch.setattr(stockx_api, "load_stockx_tokens", lambda path: {"access_token": "A", "refresh_token": "R"})
    monkeypatch.setattr(stockx_api, "refresh_access_token", lambda: pytest.fail("must not refresh"))

    job.use_saved_token_without_refresh()

    assert stockx_api.get_valid_access_token() == "A"
    with pytest.raises(RuntimeError, match="refresh is disabled"):
        stockx_api.get_valid_access_token(rejected_token="A")


def test_the_job_report_lists_every_change(tmp_path):
    from scripts.fix_sale_dates import report
    from services.stockx_sale_dates import SaleDateResult

    result = SaleDateResult(
        orders_read=2,
        already_right=1,
        changes=[{"inventory_id": "INV-000001", "order_number": "02-EVE", "old": "10/02/2026", "new": "10/01/2026"}],
    )

    text = report(result)

    assert text.startswith("PREVIEW, nothing saved. Would change: 1")
    assert "  INV-000001 02-EVE: 10/02/2026 -> 10/01/2026" in text


def test_the_job_passes_only_as_inventory_ids(monkeypatch):
    from scripts import fix_sale_dates as job
    from services import stockx_sale_dates
    from services.stockx_sale_dates import SaleDateResult

    calls = []
    monkeypatch.setattr(job, "load_credentials", lambda: None)
    monkeypatch.setattr(job, "use_saved_token_without_refresh", lambda: None)
    monkeypatch.setattr(stockx_sale_dates, "fix_sale_dates", lambda **kw: calls.append(kw) or SaleDateResult())

    assert job.main(["--apply", "--only", "inv-000002", "INV-800039"]) == 0
    assert calls == [{"apply": True, "only": {"INV-000002", "INV-800039"}}]
