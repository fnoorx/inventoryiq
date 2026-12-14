"""PC helpers borrow the app's current StockX token without refreshing it."""

import json
from types import SimpleNamespace

import pytest
from services import worker_tokens
from services.worker_tokens import (
    WorkerTokenError,
    login_credentials,
    read_aws_stockx_tokens,
    use_shared_stockx_token,
)
from utils import stockx_api


def test_login_credentials_come_from_the_aws_cli_session(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "inventory-iq-dev")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        payload = {"AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": "ST"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

    assert login_credentials(run=run) == {
        "aws_access_key_id": "AK", "aws_secret_access_key": "SK", "aws_session_token": "ST",
    }
    assert calls == [["aws", "configure", "export-credentials", "--profile", "inventory-iq-dev", "--format", "process"]]

    expired = lambda args, **kwargs: SimpleNamespace(returncode=255, stdout="")
    with pytest.raises(WorkerTokenError, match="run `aws login --profile inventory-iq-dev` on the PC"):
        login_credentials(run=expired)


class FakeSecrets:
    def __init__(self, *tokens):
        self.tokens, self.reads = list(tokens), []

    def __call__(self, **keys):
        return self

    def get_secret_value(self, SecretId):
        self.reads.append(SecretId)
        access = self.tokens.pop(0) if len(self.tokens) > 1 else self.tokens[0]
        return {"SecretString": json.dumps({"access_token": access, "refresh_token": "R"})}


def test_the_token_is_read_from_aws_and_never_refreshed_with_stockx(monkeypatch):
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "arn:secret")
    monkeypatch.setattr(stockx_api, "token_store", {"access_token": None, "refresh_token": None, "expires_at": None})
    monkeypatch.setattr(stockx_api, "refresh_access_token", lambda: pytest.fail("must not refresh with StockX"))
    secrets = FakeSecrets("A1", "A2")
    read = lambda: read_aws_stockx_tokens(credentials=dict, client_factory=secrets)

    use_shared_stockx_token(read=read)

    assert stockx_api.get_valid_access_token() == "A1"
    # StockX rejected A1: the worker re-reads AWS and gets the service's new token.
    assert stockx_api.get_valid_access_token(rejected_token="A1") == "A2"
    # Rejected again with nothing newer in AWS: give up, no StockX refresh.
    assert stockx_api.get_valid_access_token(rejected_token="A2") is None
    assert secrets.reads == ["arn:secret"] * 3


def test_a_missing_secret_setting_or_unreadable_secret_is_reported(monkeypatch):
    monkeypatch.delenv("STOCKX_TOKEN_SECRET_ARN", raising=False)
    with pytest.raises(WorkerTokenError, match="STOCKX_TOKEN_SECRET_ARN is missing"):
        read_aws_stockx_tokens(credentials=dict, client_factory=FakeSecrets("A"))

    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "arn:secret")

    class Denied:
        def get_secret_value(self, SecretId):
            raise PermissionError("AccessDenied")

    with pytest.raises(WorkerTokenError, match="couldn't read the StockX token from AWS"):
        read_aws_stockx_tokens(credentials=dict, client_factory=lambda **keys: Denied())


def test_explicit_secret_and_profile_do_not_modify_process_settings(monkeypatch):
    monkeypatch.delenv("STOCKX_TOKEN_SECRET_ARN", raising=False)
    monkeypatch.setenv("AWS_PROFILE", "unchanged-profile")
    secrets = FakeSecrets("current-access")
    tokens = read_aws_stockx_tokens(credentials=dict, client_factory=secrets, secret_id="explicit-secret")
    assert tokens["access_token"] == "current-access" and secrets.reads == ["explicit-secret"]
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"AccessKeyId": "AK", "SecretAccessKey": "SK"}))
    login_credentials(run=run, profile="explicit-profile")
    assert calls[0] == ["aws", "configure", "export-credentials", "--profile", "explicit-profile", "--format", "process"]
    assert worker_tokens.aws_profile() == "unchanged-profile"
