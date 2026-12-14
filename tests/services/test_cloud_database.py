import json

import pytest
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine

from scripts import cloud_database
from scripts.database_transfer import summarize_database
from services.database_schema import ensure_database_schema
from services.inventory_repository import InventoryRepository, InventoryUnitInput


def test_cloud_dry_run_transfer_and_sqlite_recovery(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    source_path = tmp_path / "source.db"
    repository = InventoryRepository(source_path)
    repository.create_unit(InventoryUnitInput(
        location="TEST", purchase_date="2026-09-30", item_type="Footwear",
        style_code="TEST", product_name="Test", size="10", price_paid=10,
    ))
    repository.engine.dispose()
    orders = tmp_path / "orders.json"
    orders.write_text(json.dumps({"processed_order_numbers": ["test-order"]}))
    destination = tmp_path / "destination.db"
    ensure_database_schema(destination)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{destination.as_posix()}")
    monkeypatch.setenv("DEPLOYMENT_BUCKET", "test-bucket")
    monkeypatch.setenv("AWS_REGION", "ca-central-1")
    monkeypatch.setattr(cloud_database, "configure_aws_database", lambda: None)
    recovered = tmp_path / "recovered.db"

    def download(bucket, key, filename):
        assert bucket == "test-bucket"
        shutil.copy2(orders if key.endswith("orders.json") else source_path, filename)

    def upload(filename, bucket, key):
        assert key == "database-backups/test/inventory.db"
        shutil.copy2(filename, recovered)

    monkeypatch.setattr(cloud_database.boto3, "client", lambda *a, **k: SimpleNamespace(
        download_file=download, upload_file=upload,
    ))
    engine = create_engine(f"sqlite:///{destination.as_posix()}")
    try:
        for action, expected_count in (("dry-run", 0), ("transfer", 1), ("export-sqlite", 1)):
            monkeypatch.setattr(sys, "argv", ["cloud_database", action, "--prefix", "test"])
            cloud_database.main()
            with engine.connect() as connection:
                assert summarize_database(connection).inventory_count == expected_count
        restored = create_engine(f"sqlite:///{recovered.as_posix()}")
        try:
            with restored.connect() as connection:
                summary = summarize_database(connection)
                assert summary.inventory_count == 1
                assert summary.processed_order_count == 1
                assert summary.highest_sequence == 1
        finally:
            restored.dispose()
    finally:
        engine.dispose()


def test_run_cloud_job_starts_the_task_waits_and_exits_with_its_code(monkeypatch, tmp_path, capsys):
    from scripts import run_cloud_job

    outputs = tmp_path / "outputs.json"
    outputs.write_text(json.dumps({key: {"value": value} for key, value in {
        "ecs_cluster_name": "inventory-iq", "ecs_task_definition_arn": "arn:task:7",
        "public_subnet_ids": ["s1"], "ecs_security_group_id": "sg1",
    }.items()}))

    class Ecs:
        def run_task(self, **request):
            self.request = request
            return {"tasks": [{"taskArn": "arn:aws:ecs:task/inventory-iq/abc123"}]}

        def describe_tasks(self, cluster, tasks):
            return {"tasks": [{"lastStatus": "STOPPED", "containers": [{"exitCode": 0}],
                               "stoppedReason": "Essential container exited"}]}

    class Logs:
        exceptions = SimpleNamespace(ResourceNotFoundException=LookupError)

        def get_log_events(self, **request):
            assert request["logStreamName"] == "ecs/bot/abc123"
            return {"events": [{"message": "Schema migration completed."}]}

    ecs = Ecs()
    monkeypatch.setattr(run_cloud_job.boto3, "client", lambda name, region_name: ecs if name == "ecs" else Logs())
    command = ["python", "-m", "scripts.cloud_database", "migrate"]
    monkeypatch.setattr(sys, "argv", ["run_cloud_job", "--outputs", str(outputs), *command])

    with pytest.raises(SystemExit) as stopped:
        run_cloud_job.main()

    assert stopped.value.code == 0
    assert ecs.request["overrides"] == {"containerOverrides": [{"name": "bot", "command": command}]}
    assert capsys.readouterr().out.splitlines() == [
        "Started job: arn:aws:ecs:task/inventory-iq/abc123", "Job status: STOPPED",
        "Schema migration completed.", "Exit code: 0; reason: Essential container exited",
    ]
