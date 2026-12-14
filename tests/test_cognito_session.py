"""
How a Cognito login and a token renewal fail, and what each failure becomes.

Covers: the errors of the SRP handshake and the fallback from a failed
refresh to a new login.
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from custom_components.radoff.api.auth import (
    AuthInvalidError,
    AuthUnavailableError,
    CognitoSession,
    authenticate_user,
)

from .conftest import auth_result, patch_authenticate_user, patch_cognito_refresh

POOL_REGION = "eu-west-1"
POOL_ID = f"{POOL_REGION}_TestPool01"
CLIENT_ID = "test-client-id"


def _login() -> dict[str, Any]:
    return authenticate_user(
        username="user@example.com",
        password="hunter2",
        client_id=CLIENT_ID,
        pool_id=POOL_ID,
        pool_region=POOL_REGION,
    )


def _expired_session() -> CognitoSession:
    """Return a session holding a stale token and a refresh token."""
    session = CognitoSession(
        username="user@example.com",
        password="hunter2",
        client_id=CLIENT_ID,
        pool_id=POOL_ID,
        pool_region=POOL_REGION,
    )
    session.tokens = {"IdToken": "stale-token"}
    session._token_expires_at = 0  # noqa: SLF001
    session._refresh_token = "refresh-token-0"  # noqa: SLF001
    return session


def test_an_unreachable_endpoint_is_unavailable_not_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Cognito endpoint that cannot be reached raises `AuthUnavailableError`, which says nothing about the password."""
    patch_authenticate_user(
        monkeypatch, exception=EndpointConnectionError(endpoint_url="unreachable")
    )

    with pytest.raises(AuthUnavailableError):
        _login()


def test_throttling_is_unavailable_not_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cognito throttling the login raises `AuthUnavailableError`, not an auth failure."""
    patch_authenticate_user(
        monkeypatch,
        exception=ClientError(
            {"Error": {"Code": "TooManyRequestsException"}}, "InitiateAuth"
        ),
    )

    with pytest.raises(AuthUnavailableError):
        _login()


def test_a_login_with_no_authentication_data_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handshake that returns nothing raises `AuthInvalidError`."""
    patch_authenticate_user(monkeypatch, result=None)

    with pytest.raises(AuthInvalidError):
        _login()


def test_a_failed_refresh_falls_back_to_a_new_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One rejected refresh is answered with a new SRP login, which returns its token and clears the failure count."""
    session = _expired_session()
    patch_cognito_refresh(
        monkeypatch,
        exception=ClientError(
            {"Error": {"Code": "NotAuthorizedException"}}, "GetTokensFromRefreshToken"
        ),
    )
    patch_authenticate_user(monkeypatch, result=auth_result("srp-token"))

    assert session.get_bearer() == "srp-token"
    assert session._consecutive_refresh_failures == 0  # noqa: SLF001


def test_a_refresh_answer_without_an_id_token_falls_back_to_a_new_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh whose answer holds no `IdToken` counts as failed and is followed by a new login."""
    session = _expired_session()
    patch_cognito_refresh(monkeypatch, result={"AuthenticationResult": {}})
    patch_authenticate_user(monkeypatch, result=auth_result("srp-token"))

    assert session.get_bearer() == "srp-token"
    assert session.tokens["IdToken"] == "srp-token"
