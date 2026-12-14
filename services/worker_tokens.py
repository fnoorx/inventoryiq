"""Read the current StockX tokens for local workers without refreshing them."""

from __future__ import annotations

import json
import os
import subprocess

DEFAULT_AWS_PROFILE = "inventory-iq-dev"
LOGIN_HINT = "run `aws login --profile {profile}` on the PC, then try again"


class WorkerTokenError(RuntimeError):
    """The worker could not read the InventoryIQ service's StockX token."""


def aws_profile() -> str:
    return os.getenv("AWS_PROFILE", "").strip() or DEFAULT_AWS_PROFILE


def login_credentials(run=subprocess.run, *, profile: str | None = None) -> dict:
    """Short-lived credentials from the PC's ``aws login`` session."""
    profile = profile or aws_profile()
    try:
        completed = run(
            ["aws", "configure", "export-credentials", "--profile", profile, "--format", "process"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkerTokenError(f"the AWS CLI could not run ({exc}); " + LOGIN_HINT.format(profile=profile)) from None
    if completed.returncode != 0:
        raise WorkerTokenError("the AWS login has expired or is missing; " + LOGIN_HINT.format(profile=profile))
    try:
        values = json.loads(completed.stdout)
        return {
            "aws_access_key_id": values["AccessKeyId"],
            "aws_secret_access_key": values["SecretAccessKey"],
            "aws_session_token": values.get("SessionToken"),
        }
    except (ValueError, KeyError, TypeError):
        raise WorkerTokenError("the AWS CLI returned unreadable credentials; " + LOGIN_HINT.format(profile=profile)) from None


def read_aws_stockx_tokens(credentials=login_credentials, client_factory=None, *, secret_id: str | None = None) -> dict:
    """The InventoryIQ service's current StockX tokens, read from Secrets Manager (read only)."""
    secret_id = (secret_id or os.getenv("STOCKX_TOKEN_SECRET_ARN", "")).strip()
    if not secret_id:
        raise WorkerTokenError("STOCKX_TOKEN_SECRET_ARN is missing from the worker's .env")
    if client_factory is None:
        import boto3

        def client_factory(**keys):
            region = os.getenv("AWS_REGION") or "ca-central-1"
            return boto3.client("secretsmanager", region_name=region, **keys)

    try:
        response = client_factory(**credentials()).get_secret_value(SecretId=secret_id)
        tokens = json.loads(response["SecretString"])
        access, refresh = tokens["access_token"], tokens["refresh_token"]
    except WorkerTokenError:
        raise
    except Exception as exc:
        raise WorkerTokenError(
            f"couldn't read the StockX token from AWS ({type(exc).__name__}); "
            + LOGIN_HINT.format(profile=aws_profile())
        ) from None
    if not access or not refresh:
        raise WorkerTokenError("the StockX token in AWS is empty")
    return {"access_token": access, "refresh_token": refresh}


def use_shared_stockx_token(read=read_aws_stockx_tokens) -> None:
    """Point this process's StockX client at the InventoryIQ service's token. Its "refresh"
    re-reads that token instead of asking StockX for a new one."""
    from utils import stockx_api

    stockx_api.token_store.update(read())
    stockx_api.token_store["expires_at"] = None

    def reread_instead_of_refresh() -> bool:
        before = stockx_api.token_store.get("access_token")
        stockx_api.token_store.update(read())
        stockx_api.token_store["expires_at"] = None
        # A different token means the InventoryIQ refreshed it; the same one means
        # StockX rejects the InventoryIQ service's current token too: give up this request.
        return stockx_api.token_store["access_token"] != before

    stockx_api.refresh_access_token = reread_instead_of_refresh
