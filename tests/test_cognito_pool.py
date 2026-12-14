"""
Which environment - API host, Cognito pool and app client - a client talks to.

Covers: production, whatever the process environment holds.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import pytest
from pycognito.aws_srp import AWSSRP

from custom_components.radoff.api import API
from custom_components.radoff.const import (
    DEFAULT_BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_POOL_ID,
    DEFAULT_POOL_REGION,
)

from .conftest import auth_result, load_fixture, make_id_token, register_domains

# Synthetic values for variables this build ignores.
ENV_POOL_ID = "eu-central-1_EnvPool01"
ENV_CLIENT_ID = "env-client-id"


def _login_target(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> dict[str, Any]:
    """Log in and list the domains once; return where each of the two went."""
    target: dict[str, Any] = {}

    def _fake_authenticate_user(self: AWSSRP) -> dict[str, Any]:
        target["pool_id"] = self.pool_id
        target["client_id"] = self.client_id
        target["region"] = self.client.meta.region_name
        return auth_result(make_id_token(["test-domain-1"]))

    monkeypatch.setattr(AWSSRP, "authenticate_user", _fake_authenticate_user)
    register_domains(
        requests_mock, load_fixture("domains_single.json"), base_url=DEFAULT_BASE_URL
    )

    api = API(username="user@example.com", password="hunter2")
    api.connect()
    api.list_domains()
    target["host"] = requests_mock.last_request.netloc
    return target


def test_the_client_talks_to_production(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Production host, pool and client, even with `RADOFF_DEV_` variables set."""
    monkeypatch.setenv("RADOFF_DEV_POOL_ID", ENV_POOL_ID)
    monkeypatch.setenv("RADOFF_DEV_CLIENT_ID", ENV_CLIENT_ID)

    assert _login_target(monkeypatch, requests_mock) == {
        "pool_id": DEFAULT_POOL_ID,
        "client_id": DEFAULT_CLIENT_ID,
        "region": DEFAULT_POOL_REGION,
        "host": urlsplit(DEFAULT_BASE_URL).netloc,
    }
