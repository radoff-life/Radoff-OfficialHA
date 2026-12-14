"""
The Cognito client is built the same way whatever AWS setup the host has.

Covers: login and refresh under a host profile botocore cannot load, and the
host's AWS profile and endpoint settings being ignored.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from botocore import UNSIGNED
from botocore.client import BaseClient
from pycognito.aws_srp import AWSSRP

from custom_components.radoff.api.auth import CognitoSession, authenticate_user

from .conftest import auth_result, make_id_token

POOL_REGION = "eu-west-1"
POOL_ID = f"{POOL_REGION}_TestPool01"
CLIENT_ID = "test-client-id"


@pytest.fixture
def hostile_aws_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give the host a default profile whose credentials botocore cannot load."""
    config = tmp_path / "config"
    config.write_text(
        "[default]\n"
        "login_session = arn:aws:iam::000000000000:user/synthetic\n"
        f"region = {POOL_REGION}\n"
    )
    credentials = tmp_path / "credentials"
    credentials.write_text("")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)


def _capture_login_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Mock the SRP handshake and record the client it would have used."""
    seen: dict[str, Any] = {}

    def _fake_authenticate_user(self: AWSSRP) -> dict[str, Any]:
        seen["client"] = self.client
        return auth_result(make_id_token(["test-domain-1"]))

    monkeypatch.setattr(AWSSRP, "authenticate_user", _fake_authenticate_user)
    return seen


def _login() -> dict[str, Any]:
    return authenticate_user(
        username="user@example.com",
        password="hunter2",
        client_id=CLIENT_ID,
        pool_id=POOL_ID,
        pool_region=POOL_REGION,
    )


@pytest.mark.usefixtures("hostile_aws_host")
def test_the_login_works_with_an_unloadable_host_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unloadable host profile does not stop the SRP login, which goes unsigned."""
    seen = _capture_login_client(monkeypatch)

    assert "AuthenticationResult" in _login()
    assert seen["client"].meta.config.signature_version is UNSIGNED


@pytest.mark.usefixtures("hostile_aws_host")
def test_the_refresh_works_with_an_unloadable_host_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unloadable host profile does not stop the refresh, which goes unsigned."""
    calls: list[tuple[str, Any]] = []

    def _fake_make_api_call(
        self: BaseClient, operation_name: str, _api_params: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append((operation_name, self.meta.config.signature_version))
        return auth_result("new-id-token", refresh_token="refresh-token-1")

    monkeypatch.setattr(BaseClient, "_make_api_call", _fake_make_api_call)
    session = CognitoSession(
        username="user@example.com",
        password="hunter2",
        client_id=CLIENT_ID,
        pool_id=POOL_ID,
        pool_region=POOL_REGION,
    )
    session._refresh_token = "refresh-token-0"  # noqa: SLF001

    session._refresh()  # noqa: SLF001

    assert calls == [("GetTokensFromRefreshToken", UNSIGNED)]
    assert session.tokens["IdToken"] == "new-id-token"


def test_the_host_aws_profile_and_endpoint_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing `AWS_PROFILE` and an `AWS_ENDPOINT_URL` change nothing in the client."""
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://elsewhere.invalid")
    seen = _capture_login_client(monkeypatch)

    _login()

    assert seen["client"].meta.endpoint_url == (
        f"https://cognito-idp.{POOL_REGION}.amazonaws.com"
    )
    assert seen["client"].meta.region_name == POOL_REGION


def test_the_host_aws_config_file_is_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A setting in the host's default `~/.aws/config` does not reach the client."""
    aws_dir = tmp_path / ".aws"
    aws_dir.mkdir()
    (aws_dir / "config").write_text("[default]\nmax_attempts = 9\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    seen = _capture_login_client(monkeypatch)

    _login()

    assert "total_max_attempts" not in seen["client"].meta.config.retries
