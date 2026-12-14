from copy import deepcopy
from types import SimpleNamespace
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
import requests

from mobile_app import catalog
from mobile_app.server import create_app


GTIN = "0040000000013"
PRODUCT_ID = "11111111-1111-4111-8111-111111111111"
VARIANT_ID = "22222222-2222-4222-8222-222222222222"
VARIANT = {
    "productId": PRODUCT_ID, "variantId": VARIANT_ID, "variantName": "test-shoe:10.5",
    "variantValue": "W 10.5", "gtins": [{"identifier": GTIN, "type": "EAN"}],
    "sizeChart": {"defaultConversion": {"size": "10.5", "type": "us w"}},
    "isFlexEligible": False, "isDirectEligible": True,
}
PRODUCT = {"productId": PRODUCT_ID, "title": "Synthetic Test Shoe", "brand": "Brand",
           "styleId": "test01-001", "productType": "sneakers", "urlKey": "synthetic-test-shoe"}


def response(status, payload=None):
    return SimpleNamespace(status_code=status, json=lambda: deepcopy(payload))


def test_market_request_catalog_deadline_stops_before_provider_get():
    get = Mock()
    instance = catalog.StockxCatalog(get=get, headers_fn=lambda _: {},
        lookup_fn=lambda form, read_json: read_json("/catalog/products/variants/gtins/" + form))
    with pytest.raises(catalog.CatalogError, match="time limit"):
        instance.lookup(GTIN, deadline=time.monotonic() - 1)
    get.assert_not_called()


def test_cold_market_catalog_get_uses_remaining_budget():
    get = Mock(side_effect=requests.Timeout())
    instance = catalog.StockxCatalog(get=get, headers_fn=lambda _: {},
        lookup_fn=lambda form, read_json: read_json("/catalog/products/variants/gtins/" + form))
    with pytest.raises(catalog.CatalogError, match="reached"):
        instance.lookup(GTIN, deadline=time.monotonic() + 4)
    connect, read = get.call_args.kwargs["timeout"]
    assert 0 < connect < 3 and 0 < read < 6 and connect + read < 4


@pytest.fixture
def reader(monkeypatch):
    calls = []
    variant, product = deepcopy(VARIANT), deepcopy(PRODUCT)

    def get(url, **kwargs):
        calls.append((url, kwargs))
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == (3, 6)
        return response(200, variant if "/gtins/" in url else product)

    monkeypatch.setattr(catalog.time, "sleep", lambda _: None)
    instance = catalog.StockxCatalog(get=get, headers_fn=lambda _: {"Authorization": "synthetic-test-only"})
    return instance, calls, variant, product


def test_existing_gtin_service_uses_only_injected_catalog_gets(reader, monkeypatch):
    from services import stockx_gtin_lookup
    monkeypatch.setattr(stockx_gtin_lookup, "get_variant_by_gtin", lambda _: pytest.fail("normal token refresh/auth path must not run"))
    monkeypatch.setattr(stockx_gtin_lookup, "get_product", lambda _: pytest.fail("normal token refresh/auth path must not run"))
    instance, calls, _, _ = reader
    payload = instance.lookup(GTIN)
    assert payload["status"] == "matched"
    product = payload["product"]
    assert product["product_id"] == PRODUCT_ID and product["variant_id"] == VARIANT_ID
    assert product["variant_value"] == "W 10.5" and product["size_system"] == "us w"
    assert product["is_flex_eligible"] is False
    assert product["product_type"] == "sneakers"
    assert len(calls) == 2 and all("/catalog/products/" in url for url, _ in calls)
    assert "price" not in product and "cost" not in product


def test_leading_zero_equivalent_reuses_cache_without_losing_current_digits(reader):
    instance, calls, _, _ = reader
    instance.lookup(GTIN)
    payload = instance.lookup(GTIN[1:])
    assert len(calls) == 2
    assert payload["gtin"] == GTIN[1:] == payload["product"]["gtin"]


def test_unrecognized_gtin_tries_only_equivalent_forms_then_reports_not_found(reader):
    instance, calls, _, _ = reader
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return response(404)
    instance.get = get
    assert instance.lookup(GTIN)["status"] == "not_found"
    forms = [url.rsplit("/", 1)[1] for url, _ in calls]
    assert forms == catalog.gtin_forms(GTIN)
    assert all(value.zfill(14) == GTIN.zfill(14) for value in forms)
    assert instance.lookup(GTIN)["product"] is None
    assert len(calls) == 3


@pytest.mark.parametrize("status,expected", [(401, 503), (403, 503), (429, 429), (500, 502), (302, 502), (400, 502)])
def test_provider_failures_are_not_reported_as_no_match_or_cached(reader, status, expected):
    instance, calls, _, _ = reader
    normal_get = instance.get
    instance.get = lambda *args, **kwargs: response(status)
    with pytest.raises(catalog.CatalogError) as error:
        instance.lookup(GTIN)
    assert error.value.status == expected and not instance.cache
    instance.get = normal_get
    assert instance.lookup(GTIN)["status"] == "matched"


@pytest.mark.parametrize("value", [None, 40000000013, "0040000000014", "123", "<script>", "００４００００００００１３"])
def test_invalid_identifiers_never_reach_credentials_or_network(value):
    instance = catalog.StockxCatalog(headers_fn=lambda _: pytest.fail("invalid input must stop first"))
    with pytest.raises(catalog.CatalogError) as error:
        instance.lookup(value)
    assert error.value.status == 400


@pytest.mark.parametrize("field", ["title", "styleId"])
def test_missing_product_fields_are_incomplete_not_guessed(reader, field):
    instance, _, _, product = reader
    product[field] = None
    assert instance.lookup(GTIN)["status"] == "incomplete"


def test_unknown_eligibility_and_size_system_stay_unknown(reader):
    instance, _, variant, _ = reader
    variant.update(sizeChart=None, isFlexEligible=None, isDirectEligible="false")
    product = instance.lookup(GTIN)["product"]
    assert product["size_system"] == "" and product["variant_value"] == "W 10.5"
    assert product["is_flex_eligible"] is None and product["is_direct_eligible"] is None


def test_conflicting_gtin_or_product_ids_never_become_matches(reader):
    instance, _, variant, product = reader
    variant["gtins"] = [{"identifier": "0040000000037"}]
    with pytest.raises(catalog.CatalogError, match="different GTIN"):
        instance.lookup(GTIN)
    variant["gtins"] = VARIANT["gtins"]
    product["productId"] = VARIANT_ID
    with pytest.raises(catalog.CatalogError, match="conflicting product"):
        instance.lookup(GTIN)


def test_malformed_product_id_cannot_change_the_catalog_path(reader):
    instance, calls, variant, _ = reader
    variant["productId"] = "../selling/listings"
    with pytest.raises(catalog.CatalogError, match="identifier"):
        instance.lookup(GTIN)
    assert len(calls) == 1


def test_network_errors_do_not_expose_raw_headers_or_tokens(reader):
    instance, _, _, _ = reader
    def fail(*args, **kwargs):
        raise requests.Timeout("synthetic-private-token")
    instance.get = fail
    with pytest.raises(catalog.CatalogError) as error:
        instance.lookup(GTIN)
    assert "synthetic-private-token" not in str(error.value)


def test_saved_credentials_are_read_without_editing_or_exporting(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    original = b"STOCKX_API_KEY=synthetic-key\nSTOCKX_ACCESS_TOKEN=synthetic-access\nUNRELATED_SETTING=not-loaded\n"
    path.write_bytes(original)
    monkeypatch.delenv("STOCKX_API_KEY", raising=False)
    monkeypatch.delenv("STOCKX_ACCESS_TOKEN", raising=False)
    before = dict(catalog.os.environ)
    headers = catalog.local_headers(path)
    assert headers["Authorization"] == "Bearer synthetic-access"
    assert path.read_bytes() == original and dict(catalog.os.environ) == before


def test_missing_credentials_are_clear_and_never_trigger_refresh(tmp_path, monkeypatch):
    monkeypatch.delenv("STOCKX_API_KEY", raising=False)
    monkeypatch.delenv("STOCKX_ACCESS_TOKEN", raising=False)
    with pytest.raises(catalog.CatalogError, match="not configured"):
        catalog.local_headers(tmp_path / ".env")


def test_phone_endpoint_calls_catalog_once_and_rejects_foreign_or_malformed_requests(reader):
    instance, calls, _, _ = reader
    client = create_app(catalog=instance).test_client()
    headers = {"Origin": "http://localhost", "X-Scan-Request": "1"}
    response = client.post("/api/lookup", json={"gtin": GTIN}, headers=headers)
    assert response.status_code == 200 and response.json["status"] == "matched"
    assert len(calls) == 2
    for body in ([GTIN], {"gtin": 40000000013}, {"gtin": GTIN, "price": "10"}, {"gtin": "bad"}):
        assert client.post("/api/lookup", json=body, headers=headers).status_code == 400
    assert client.post("/api/lookup", json={"gtin": GTIN}, headers={**headers, "Origin": "https://foreign.invalid"}).status_code == 403
    assert len(calls) == 2


def test_endpoint_sanitizes_unexpected_errors_and_remains_no_store():
    def fail(_):
        raise RuntimeError("synthetic-private-token")
    client = create_app(catalog=SimpleNamespace(lookup=fail)).test_client()
    response = client.post("/api/lookup", json={"gtin": GTIN}, headers={"Origin": "http://localhost", "X-Scan-Request": "1"})
    assert response.status_code == 502 and b"synthetic-private-token" not in response.data
    assert response.headers["Cache-Control"] == "no-store"


def test_catalog_mapping_import_does_not_load_bot_credentials_sheets_or_database():
    result = subprocess.run([sys.executable, "-c", "import sys; import services.stockx_gtin_lookup; assert all(name not in sys.modules for name in ('services.stockx', 'utils.stockx_api', 'services.credentials', 'services.sheets', 'services.database'))"],
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()


def test_aws_headers_use_current_aws_access_not_local_token_without_export_or_file_edits(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    original = b"STOCKX_API_KEY=synthetic-key\nSTOCKX_ACCESS_TOKEN=stale-local\n"
    path.write_bytes(original)
    monkeypatch.delenv("STOCKX_API_KEY", raising=False)
    monkeypatch.setenv("STOCKX_ACCESS_TOKEN", "stale-process")
    before = dict(catalog.os.environ)
    settings = {"profile": "synthetic-profile", "region": "ca-central-1", "secret_id": "synthetic-secret"}
    calls = []
    def read(**kwargs):
        calls.append(kwargs)
        return {"access_token": "synthetic-current", "refresh_token": "must-not-be-used"}
    headers = catalog.aws_headers(path, settings, token_reader=read)
    assert headers == {"x-api-key": "synthetic-key", "Authorization": "Bearer synthetic-current"}
    assert calls[0]["secret_id"] == "synthetic-secret"
    assert path.read_bytes() == original and dict(catalog.os.environ) == before
    assert "must-not-be-used" not in str(headers)


def test_configured_aws_failure_does_not_fall_back_to_local_credentials(tmp_path, monkeypatch):
    from services.worker_tokens import WorkerTokenError
    path = tmp_path / ".env"
    path.write_text("STOCKX_API_KEY=synthetic-key\nSTOCKX_ACCESS_TOKEN=stale-local\n", encoding="utf-8")
    config = tmp_path / "aws.json"
    config.write_text('{"profile":"test-profile","region":"ca-central-1","secret_id":"test-secret"}', encoding="utf-8")
    monkeypatch.setattr(catalog, "AWS_CONFIG_PATH", config)
    monkeypatch.setattr(catalog, "local_headers", lambda _: pytest.fail("AWS mode must fail closed"))
    def fail(**kwargs):
        raise WorkerTokenError("private AWS detail must not escape")
    from services import worker_tokens
    monkeypatch.setattr(worker_tokens, "read_aws_stockx_tokens", fail)
    with pytest.raises(catalog.CatalogError) as error:
        catalog.preview_headers(path)
    assert "aws login --profile test-profile" in str(error.value)
    assert "private AWS detail" not in str(error.value)


def test_aws_rejection_rereads_once_and_retries_only_a_new_access_token(reader):
    instance, calls, _, _ = reader
    tokens = iter(["old", "new"])
    instance.headers_fn = lambda _: {"Authorization": "Bearer " + next(tokens)}
    normal_get = instance.get
    def get(url, **kwargs):
        if kwargs["headers"]["Authorization"] == "Bearer old":
            calls.append((url, kwargs))
            return response(401)
        return normal_get(url, **kwargs)
    instance.get = get
    assert instance.lookup(GTIN)["status"] == "matched"
    assert len(calls) == 3


def test_aws_rejection_with_unchanged_token_does_not_retry_the_catalog(reader):
    instance, calls, _, _ = reader
    reads = []
    def headers(_):
        reads.append(1)
        return {"Authorization": "Bearer unchanged"}
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return response(401)
    instance.headers_fn, instance.get = headers, get
    with pytest.raises(catalog.CatalogError, match="authorization"):
        instance.lookup(GTIN)
    assert len(reads) == 2 and len(calls) == 1


@pytest.mark.parametrize("settings", [{}, {"profile": "test"}, {"profile": "test", "region": "", "secret_id": "test"}])
def test_incomplete_aws_settings_stop_before_secret_access(tmp_path, settings):
    with pytest.raises(catalog.CatalogError, match="settings"):
        catalog.aws_headers(tmp_path / ".env", settings, token_reader=lambda **kwargs: pytest.fail("must not read secret"))
