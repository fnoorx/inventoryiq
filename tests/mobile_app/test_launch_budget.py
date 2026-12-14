from copy import deepcopy
from decimal import Decimal
from itertools import combinations
from threading import Event
import time

import pytest

from mobile_app.server import create_app
from mobile_app.launch_budget import budget_amount, rank_launch_result
from mobile_app.source_jobs import SourceScanJobs


def row(product, cost, profit, size="10"):
    return {"product_id": product, "name": product, "style_codes": [product],
            "checkout_price_cad": cost, "listed_price_cad": None,
            "profit_cad": profit, "size": size, "seller_payout_cad": None}


def test_budget_maximizes_profit_rather_than_greedy_roi_and_never_mutates_source():
    result = {"candidates": [row("A", "60.00", "60.00"), row("B", "50.00", "49.00"),
                             row("C", "50.00", "49.00")]}
    before = deepcopy(result)
    planned = rank_launch_result(result, "100.00")
    assert [item["product_id"] for item in planned["candidates"]] == ["B", "C"]
    assert planned["total_checkout_price_cad"] == "100.00"
    assert planned["total_profit_cad"] == "98.00"
    assert planned["budget_cad"] == "100.00"
    assert result == before
    roi = rank_launch_result(result)
    assert [item["product_id"] for item in roi["candidates"]] == ["A", "B", "C"]


def test_decimal_cents_and_one_best_size_per_product():
    result = {"candidates": [row("A", "0.10", "0.03", "9"),
                             row("A", "0.10", "0.04", "10"), row("B", "0.20", "0.05")]}
    planned = rank_launch_result(result, Decimal("0.30"))
    assert [(item["product_id"], item["size"]) for item in planned["candidates"]] == [("A", "10"), ("B", "10")]
    assert planned["total_checkout_price_cad"] == "0.30"
    assert planned["total_profit_cad"] == "0.09"
    assert planned["candidate_count"] == 2


def test_unknown_money_and_identity_are_reported_not_zero_filled():
    rows = [row("A", None, "10.00"), row("B", "10.00", None),
            row("C", "0.00", "10.00"), row("D", "10.001", "10.00"),
            row("E", "10.00", "NaN"), {"checkout_price_cad": "10.00", "profit_cad": "10.00"},
            row("F", "10.00", "5.00")]
    result = {"candidates": rows}
    planned = rank_launch_result(result, "20.00")
    assert planned["excluded_count"] == 6
    assert planned["candidates"][0]["seller_payout_cad"] is None
    assert planned["candidates"][0]["listed_price_cad"] is None
    assert result["candidates"][0]["checkout_price_cad"] is None
    repeated = rank_launch_result(rank_launch_result(result), "20.00")
    assert repeated["excluded_count"] == 6


@pytest.mark.parametrize("budget", ["", "N/A", "-1", "0", "1.001", "1e3", "NaN", "Infinity", "100000.01", True, 20.5, [], {}])
def test_invalid_or_inexact_budget_is_rejected(budget):
    with pytest.raises(ValueError):
        budget_amount(budget)


def test_source_only_scans_keep_totals_unavailable():
    output = rank_launch_result({"profitability_available": False, "items": [row("A", None, None)]}, "200.00")
    assert output["status"] == "unavailable"
    assert output["total_checkout_price_cad"] is None
    assert output["total_profit_cad"] is None
    assert output["candidates"] == []


def test_no_fit_is_an_empty_plan_not_a_missing_money_substitution():
    output = rank_launch_result({"candidates": [row("A", "50.00", "10.00")]}, "49.99")
    assert output["candidate_count"] == 1
    assert output["candidates"] == []
    assert output["message"] == "No eligible products fit this budget."


def test_exact_planner_matches_small_exhaustive_search():
    rows = [row(str(i), str(cost), str(profit)) for i, (cost, profit) in enumerate([(12, 4), (13, 6), (25, 9), (33, 11), (41, 15), (9, 3)])]
    for budget in (10, 25, 50, 77, 100):
        expected = max(sum(Decimal(item["profit_cad"]) for item in choice)
                       for count in range(len(rows) + 1) for choice in combinations(rows, count)
                       if sum(Decimal(item["checkout_price_cad"]) for item in choice) <= budget)
        assert Decimal(rank_launch_result({"candidates": rows}, budget)["total_profit_cad"]) == expected


def test_work_limit_reports_instead_of_returning_partial_ranking(monkeypatch):
    monkeypatch.setattr("mobile_app.launch_budget.MAX_FRONTIER", 1)
    with pytest.raises(ValueError, match="too large"):
        rank_launch_result({"candidates": [row("A", "1", "1")]}, "2")
    with pytest.raises(ValueError, match="too many"):
        rank_launch_result({"candidates": [row(str(i), "1", "1") for i in range(201)]}, "2")


def _ready(jobs, job_id):
    for _ in range(100):
        result = jobs.get("launch", job_id)
        if result["status"] != "running":
            return result
        time.sleep(.01)
    raise AssertionError("Synthetic scan did not finish")


def test_ranking_route_reuses_completed_result_without_any_new_provider_call():
    calls = []
    jobs = SourceScanJobs(launch_runner=lambda: calls.append(1) or [])
    try:
        record = jobs.start("launch")
        _ready(jobs, record["id"])
        # Already computed candidates; no provider or business data access.
        with jobs.lock:
            jobs.jobs["launch"]["result"] = {"candidates": [row("A", "10.10", "2.02"), row("B", "20.20", "3.03")]}
        before = deepcopy(jobs.get("launch", record["id"]))
        client = create_app(source_scans=jobs).test_client()
        path = f"/api/source-scans/launch/{record['id']}/ranking"
        assert client.post(path, json={"budget_cad": "30.30"}).status_code == 403
        headers = {"X-Scan-Request": "1"}
        output = client.post(path, json={"budget_cad": "30.30"}, headers=headers)
        assert output.status_code == 200
        assert output.json["total_checkout_price_cad"] == "30.30"
        assert output.json["total_profit_cad"] == "5.05"
        assert output.json["job_id"] == record["id"]
        assert output.json["scan_started_at"] == before["started_at"]
        assert client.post(path, json={"budget_cad": None}, headers=headers).json["ranking_mode"] == "roi"
        for body in ({"budget_cad": 30.30}, {"budget_cad": "-1"}, {"budget_cad": "1", "extra": True}, {}):
            assert client.post(path, json=body, headers=headers).status_code == 400
        assert client.post(path, data=b"x" * 257, headers=headers).status_code == 400
        assert client.post("/api/source-scans/launch/" + "0" * 32 + "/ranking", json={"budget_cad": "1"}, headers=headers).status_code == 404
        assert jobs.get("launch", record["id"]) == before
        assert calls == [1]
    finally:
        jobs.close()


def test_running_scan_cannot_be_ranked_and_source_only_scan_is_explicit():
    finish = Event()
    jobs = SourceScanJobs(launch_runner=lambda: finish.wait(5) and [{"name": "source only"}])
    try:
        record = jobs.start("launch")
        with pytest.raises(ValueError, match="completed"):
            jobs.rank_launch(record["id"], "10")
        finish.set()
        _ready(jobs, record["id"])
        assert jobs.rank_launch(record["id"], "10")["status"] == "unavailable"
    finally:
        finish.set()
        jobs.close()
