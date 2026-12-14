"""Run the specifically approved export-only task on the deployed image."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
import zlib


def main():
    import boto3
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outputs", required=True)
    parser.add_argument("--directory", required=True)
    args = parser.parse_args()
    directory = Path(args.directory)
    directory.mkdir(parents=True, exist_ok=False)
    settings = {key: item["value"] for key, item in json.loads(Path(args.outputs).read_text(encoding="utf-8-sig")).items()}
    definition = settings["ecs_task_definition_arn"]
    if not definition.endswith("task-definition/inventory-iq-production:22"):
        raise ValueError("Only the approved deployed task definition 22 may be used.")
    ecs = boto3.client("ecs", region_name="ca-central-1")
    logs = boto3.client("logs", region_name="ca-central-1")
    s3 = boto3.client("s3", region_name="ca-central-1")
    deployed = ecs.describe_services(cluster=settings["ecs_cluster_name"], services=["inventory-iq"])["services"][0]
    if deployed["taskDefinition"] != definition or deployed["desiredCount"] != 1:
        raise ValueError("The deployed service changed. Review the export plan again.")
    task_definition = ecs.describe_task_definition(taskDefinition=definition)["taskDefinition"]
    container = next(item for item in task_definition["containerDefinitions"] if item["name"] == "bot")
    if container.get("entryPoint"):
        raise ValueError("An unreviewed entrypoint could start the bot; export refused.")
    environment = {item["name"]: item["value"] for item in container.get("environment", [])}
    bucket = environment["DEPLOYMENT_BUCKET"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"database-backups/phone-rehearsal-{stamp}/source.json.gz"
    source = Path(__file__).with_name("rehearsal_export_job.py").read_bytes()
    encoded = base64.b64encode(zlib.compress(source)).decode("ascii")
    command = ["python", "-c", f"import base64,zlib;exec(zlib.decompress(base64.b64decode('{encoded}')))", key]
    request = dict(cluster=settings["ecs_cluster_name"], taskDefinition=definition,
        launchType="FARGATE", count=1, startedBy="inventoryiq-readonly-copy",
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": settings["public_subnet_ids"], "securityGroups": [settings["ecs_security_group_id"]],
            "assignPublicIp": "ENABLED"}},
        overrides={"containerOverrides": [{"name": "bot", "command": command}]})
    (directory / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
    response = ecs.run_task(**request)
    if response.get("failures") or len(response.get("tasks", [])) != 1:
        raise RuntimeError("AWS did not start the export task.")
    arn = response["tasks"][0]["taskArn"]
    (directory / "task.json").write_text(json.dumps({"task_arn": arn, "bucket": bucket, "key": key,
        "script_sha256": hashlib.sha256(source).hexdigest()}, indent=2), encoding="utf-8")
    print(f"Read-only export task started: {arn.rsplit('/', 1)[-1]}", flush=True)
    previous = None
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        task = ecs.describe_tasks(cluster=settings["ecs_cluster_name"], tasks=[arn])["tasks"][0]
        status = task["lastStatus"]
        if previous != status:
            print(f"Export task: {status}", flush=True)
            previous = status
        if status == "STOPPED":
            break
        time.sleep(5)
    else:
        ecs.stop_task(cluster=settings["ecs_cluster_name"], task=arn, reason="Read-only export timed out")
        raise RuntimeError("Export timed out; only the export task was stopped.")
    events = logs.get_log_events(logGroupName="/ecs/inventory-iq-production",
        logStreamName="ecs/bot/" + arn.rsplit("/", 1)[-1], startFromHead=True)["events"]
    for event in events:
        print(event["message"], flush=True)
    if task["containers"][0].get("exitCode") != 0:
        raise RuntimeError("The export failed; no source data was changed.")
    result = next(json.loads(event["message"]) for event in events if event["message"].startswith('{"key":'))
    if result["key"] != key:
        raise ValueError("The exported backup key does not match this request.")
    path = directory / "source.json.gz"
    s3.download_file(bucket, key, str(path))
    if hashlib.sha256(path.read_bytes()).hexdigest() != result["sha256"]:
        raise ValueError("Downloaded snapshot checksum mismatch.")
    (directory / "export-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"Downloaded and SHA256 verified: {path}", flush=True)


if __name__ == "__main__":
    main()
