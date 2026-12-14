"""Fixtures for exercising signed workflow requests with synthetic data."""

import time

import pytest


@pytest.fixture
def preview_workflow_headers():
    def sign_in(client, workflow, origin):
        with client.session_transaction(base_url=origin) as session:
            session["authenticated_at"] = time.time()
        headers = {"X-Scan-Request": "1", "Origin": origin}
        config = client.get(f"/api/{workflow}/config", base_url=origin, headers=headers)
        assert config.status_code == 200
        assert config.json["enabled"] is True and config.json["scope"] == "isolated_test"
        return {**headers, "X-CSRF-Token": config.json["csrf_token"]}

    return sign_in
