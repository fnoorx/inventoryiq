import gzip
import hashlib
import json

import pytest
from sqlalchemy import create_engine, select

from scripts.import_rehearsal_snapshot import copy_tables, read_archive
from services.database_tables import metadata, inventory_units, inventory_id_sequence


def snapshot():
    return {"format": 1, "tls": True, "exported_at": "2026-11-16T00:00:00+00:00",
        "tables": {
            "alembic_version": {"columns": ["version_num"], "rows": ['{"version_num":"f74b1a9d2c63"}']},
            "inventory_id_sequence": {"columns": ["sequence_number", "allocated_at"],
                "rows": ['{"sequence_number":12,"allocated_at":"2026-11-16"}']},
            "inventory_units": {"columns": ["inventory_id", "location", "purchase_date", "item_type",
                "style_code", "product_name", "size", "price_paid", "total_cost", "status",
                "sheet_sync_status", "created_at", "updated_at"], "rows": [json.dumps({
                    "inventory_id": "INV-000012", "location": "Test", "purchase_date": "11/16/2026",
                    "item_type": "Footwear", "style_code": "TEST-1", "product_name": "Copied shoe",
                    "size": "9.0", "price_paid": 100.5, "total_cost": 113.57, "status": "Inventory",
                    "sheet_sync_status": "synced", "created_at": "2026-11-16", "updated_at": "2026-11-16"})]}},
        "workbook": {"read_at": "2026-11-16T00:00:01+00:00", "tabs": {
            "Sales": [["Inventory ID"]], "Sales by Other": [["Style Code"]], "ITEMS ON HOLD": [["ITEM"]]}}}


def test_archive_requires_the_independently_recorded_digest_and_known_revision(tmp_path):
    payload = snapshot()
    path = tmp_path / "source.json.gz"
    path.write_bytes(gzip.compress(json.dumps(payload).encode()))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert read_archive(path, digest)[0] == payload
    with pytest.raises(ValueError, match="SHA256"):
        read_archive(path, "0" * 64)
    payload["tables"]["alembic_version"]["rows"] = ['{"version_num":"unknown_future_revision"}']
    path.write_bytes(gzip.compress(json.dumps(payload).encode()))
    with pytest.raises(ValueError, match="revision"):
        read_archive(path, hashlib.sha256(path.read_bytes()).hexdigest())


def test_whole_copy_preserves_ids_money_and_source_fields_without_overwriting(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'copy.sqlite3').as_posix()}")
    metadata.create_all(engine)
    payload = snapshot()
    try:
        with engine.begin() as connection:
            assert copy_tables(connection, payload) == {"inventory_id_sequence": 1, "inventory_units": 1}
        with engine.connect() as connection:
            row = connection.execute(select(inventory_units)).mappings().one()
            assert row["inventory_id"] == "INV-000012" and row["total_cost"] == 113.57
            assert row["receipt_reference"] == "" and row["app_request_id"] is None
            assert connection.execute(select(inventory_id_sequence.c.sequence_number)).scalar_one() == 12
        with pytest.raises(ValueError, match="not empty"):
            with engine.begin() as connection:
                copy_tables(connection, payload)
        with engine.connect() as connection:
            assert len(connection.execute(select(inventory_units)).all()) == 1
    finally:
        engine.dispose()


def test_unknown_source_column_aborts_the_entire_new_copy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'copy.sqlite3').as_posix()}")
    metadata.create_all(engine)
    payload = snapshot()
    payload["tables"]["inventory_units"]["columns"].append("future_unknown_column")
    try:
        with pytest.raises(ValueError, match="columns"):
            with engine.begin() as connection:
                copy_tables(connection, payload)
        with engine.connect() as connection:
            assert connection.execute(select(inventory_id_sequence)).all() == []
    finally:
        engine.dispose()


def legacy_snapshot():
    payload = snapshot()
    unit = payload["tables"]["inventory_units"]
    row = json.loads(unit["rows"][0])
    row["discord_message_id"] = "legacy-unit-message"
    unit["columns"].append("discord_message_id")
    unit["rows"] = [json.dumps(row)]
    scan = {"scan_id": "SCAN-OLD", "discord_message_id": "legacy-scan-message",
            "discord_attachment_id": "legacy-attachment", "image_sha256": "a" * 64,
            "state": "verified", "location": "Test", "purchase_date": "11/16/2026",
            "created_at": "created", "updated_at": "updated", "supplied_price": 17.25,
            "warning_details_json": '["historic"]', "raw_vision_json": '{"x":1}'}
    payload["tables"]["label_scans"] = {"columns": list(scan), "rows": [json.dumps(scan)]}
    return payload


def test_legacy_archive_keys_copy_exact_values_and_leave_source_unchanged(tmp_path):
    from services.database_tables import label_scans

    path = tmp_path / "source.json.gz"
    path.write_bytes(gzip.compress(json.dumps(legacy_snapshot()).encode()))
    original = path.read_bytes()
    payload, _ = read_archive(path, hashlib.sha256(original).hexdigest())
    before = json.dumps(payload, sort_keys=True)
    engine = create_engine(f"sqlite:///{(tmp_path / 'copy.sqlite3').as_posix()}")
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            counts = copy_tables(connection, payload)
        assert counts["inventory_units"] == counts["label_scans"] == 1
        with engine.connect() as connection:
            unit = connection.execute(select(inventory_units)).mappings().one()
            scan = connection.execute(select(label_scans)).mappings().one()
            for table_name, actual in (("inventory_units", unit), ("label_scans", scan)):
                source = json.loads(payload["tables"][table_name]["rows"][0])
                for key, value in source.items():
                    assert actual[key.replace("discord_", "source_")] == value
        assert json.dumps(payload, sort_keys=True) == before
        assert path.read_bytes() == original
    finally:
        engine.dispose()


@pytest.mark.parametrize("table,old,new", [
    ("inventory_units", "discord_message_id", "source_message_id"),
    ("label_scans", "discord_message_id", "source_message_id"),
    ("label_scans", "discord_attachment_id", "source_attachment_id"),
])
def test_ambiguous_old_and_new_columns_roll_back_whole_copy(tmp_path, table, old, new):
    from services.database_tables import label_scans

    engine = create_engine(f"sqlite:///{(tmp_path / 'copy.sqlite3').as_posix()}")
    metadata.create_all(engine)
    payload = legacy_snapshot()
    record = payload["tables"][table]
    row = json.loads(record["rows"][0])
    row[new] = row[old]
    record["columns"].append(new)
    record["rows"] = [json.dumps(row)]
    try:
        with pytest.raises(ValueError, match="Ambiguous source columns"):
            with engine.begin() as connection:
                copy_tables(connection, payload)
        with engine.connect() as connection:
            for target in (inventory_id_sequence, inventory_units, label_scans):
                assert connection.execute(select(target)).all() == []
    finally:
        engine.dispose()
