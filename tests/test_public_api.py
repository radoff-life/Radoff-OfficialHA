"""
The public layer's client: what it reads with an API key, and what each status raises.

Covers: paths and credential, domain pagination, the error taxonomy of the public
layer, `Retry-After`, minting and revoking a key, and the installation id.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
import requests

from custom_components.radoff.api import API, PublicAPI, installation_id
from custom_components.radoff.api.auth import AuthInvalidError
from custom_components.radoff.api.exceptions import (
    APIAuthError,
    APIConnectionError,
    APIDeviceNotFoundError,
    APIDomainAccessError,
    APIKeyLimitError,
    APIKeyNotReadyError,
    APIRateLimitError,
    APIServerError,
    APIUnknownDeviceTypeError,
)

from .conftest import (
    API_KEY,
    BASE_URL,
    PUBLIC_URL,
    USER_SUB,
    auth_result,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_measures_ranges,
    register_mint,
    register_public_domains,
    register_revoke,
)

DOMAIN_PREFIX = "test-domain-1"


def _public(**kwargs: Any) -> PublicAPI:
    return PublicAPI(API_KEY, domain_prefix=DOMAIN_PREFIX, **kwargs)


def _error(name: str) -> dict[str, Any]:
    return load_fixture(f"public/errors/{name}.json")


# ---------------------------------------------------------------------------
# What it reads
# ---------------------------------------------------------------------------


def test_devices_are_read_from_the_public_layer_with_the_api_key(
    requests_mock: Any,
) -> None:
    """The device list comes from `/public/v1/devices`, carrying the key as bearer."""
    register_devices(requests_mock, load_fixture("devices_page.json"), public=True)

    devices = _public().get_devices()

    assert len(devices) == 2
    request = requests_mock.request_history[0]
    assert request.url.startswith(f"{PUBLIC_URL}/devices?")
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.qs["domain_prefix"] == [DOMAIN_PREFIX]


def test_the_schema_is_read_from_the_public_layer(requests_mock: Any) -> None:
    """`measures-ranges` comes from the public layer, as the catalogue it serves."""
    register_measures_ranges(requests_mock, public=True)

    schema = _public().get_measures_ranges("sense")

    assert schema == load_fixture("public/measures_ranges/sense.json")
    assert requests_mock.request_history[0].url.startswith(
        f"{PUBLIC_URL}/measures-ranges"
    )


def test_connect_makes_no_request(requests_mock: Any) -> None:
    """An API key needs no login, so connecting sends nothing."""
    assert _public().connect() is True
    assert requests_mock.request_history == []


def test_the_domain_list_follows_every_page(requests_mock: Any) -> None:
    """Every page of `user/me/domains` is read, at the largest page size."""
    first = load_fixture("domains_multi.json")
    second = load_fixture("domains_single.json")
    first["pagination"] = {"page": 1, "page_size": 100, "total": 3, "total_pages": 2}
    second["pagination"] = {"page": 2, "page_size": 100, "total": 3, "total_pages": 2}
    register_public_domains(requests_mock, first, second)

    domains = _public().list_domains()

    assert domains == first["domains"] + second["domains"]
    assert [r.qs["page"] for r in requests_mock.request_history] == [["1"], ["2"]]
    assert {r.qs["page_size"][0] for r in requests_mock.request_history} == {"100"}


# ---------------------------------------------------------------------------
# What each status raises
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, "invalid_token", AuthInvalidError),
        (403, "invalid_api_key", APIKeyNotReadyError),
        (403, "waf_blocked", APIRateLimitError),
        (403, "foreign_domain", APIDomainAccessError),
        (403, "client_error", APIAuthError),
        (400, "bad_request", APIAuthError),
        (429, "throttled", APIRateLimitError),
        (500, "server_error", APIServerError),
    ],
)
def test_each_public_status_raises_its_own_class(
    requests_mock: Any, status: int, body: str, expected: type[Exception]
) -> None:
    """Each status and `error` of the public layer maps onto one class of the taxonomy."""
    register_devices(requests_mock, _error(body), status_code=status, public=True)

    with pytest.raises(expected) as raised:
        _public().get_devices()

    assert type(raised.value) is expected


@pytest.mark.parametrize(
    ("status", "body"), [(403, "client_error"), (400, "bad_request")]
)
def test_a_generic_403_or_400_is_never_a_domain_denial(
    requests_mock: Any, status: int, body: str
) -> None:
    """A 4xx the contract does not name stays temporary, never a refused domain."""
    register_devices(requests_mock, _error(body), status_code=status, public=True)

    with pytest.raises(APIAuthError) as raised:
        _public().get_devices()

    assert not isinstance(raised.value, APIDomainAccessError)


def test_a_403_with_forbidden_only_in_message_is_not_a_domain_denial(
    requests_mock: Any,
) -> None:
    """API Gateway's own `{"message": "Forbidden"}`, as a removed mapping answers, is temporary."""
    register_devices(
        requests_mock, {"message": "Forbidden"}, status_code=403, public=True
    )

    with pytest.raises(APIAuthError) as raised:
        _public().get_devices()

    assert not isinstance(raised.value, APIDomainAccessError)


def test_the_message_of_a_public_error_is_never_logged_or_raised(
    requests_mock: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The `message` of a public error, which can quote a hash of the header, goes nowhere."""
    body = _error("client_error")
    register_devices(requests_mock, body, status_code=403, public=True)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(APIAuthError) as raised:
        _public().get_devices()

    hashed = body["message"].rsplit("'", 2)[1]
    assert hashed not in str(raised.value)
    assert hashed not in caplog.text


def test_a_message_without_an_error_is_never_logged_or_raised(
    requests_mock: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A body with only a `message` keeps it out of the log and the exception all the same."""
    hashed = "U3ludGhldGljSGFzaE9mVGhlQXV0aG9yaXphdGlvbkg="
    register_devices(
        requests_mock,
        {"message": f"Invalid key=value pair in Authorization header: '{hashed}'."},
        status_code=403,
        public=True,
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(APIAuthError) as raised:
        _public().get_devices()

    assert hashed not in str(raised.value)
    assert hashed not in caplog.text


def test_waf_blocked_does_not_blame_the_polling_interval(requests_mock: Any) -> None:
    """A WAF block backs off without telling the user to lengthen the interval."""
    register_devices(requests_mock, _error("waf_blocked"), status_code=403, public=True)

    with pytest.raises(APIRateLimitError) as raised:
        _public().get_devices()

    assert "polling interval" not in str(raised.value)
    assert raised.value.retry_after > 0


def test_retry_after_is_a_floor_for_the_backoff(requests_mock: Any) -> None:
    """A quota 429's `Retry-After` lengthens the backoff to at least that many seconds."""
    requests_mock.get(
        f"{PUBLIC_URL}/devices",
        status_code=429,
        json=_error("quota_exceeded"),
        headers={"Retry-After": "3600"},
    )

    with pytest.raises(APIRateLimitError) as raised:
        _public().get_devices()

    assert raised.value.retry_after == 3600


def test_an_unknown_device_type_is_recognised_without_a_type_list(
    requests_mock: Any,
) -> None:
    """The public 404 of an unknown type is still an unknown type, with no valid types listed."""
    register_measures_ranges(requests_mock, public=True)

    with pytest.raises(APIUnknownDeviceTypeError) as raised:
        _public().get_measures_ranges("nope")

    assert raised.value.available == []


def test_any_other_404_on_the_schema_is_not_an_unknown_type(requests_mock: Any) -> None:
    """A 404 whose `error` is not the unknown-type one fails the call instead of emptying the schema."""
    requests_mock.get(
        f"{PUBLIC_URL}/measures-ranges",
        status_code=404,
        json={"error": "not_found", "message": "Not Found"},
    )

    with pytest.raises(APIDeviceNotFoundError):
        _public().get_measures_ranges("sense")


# ---------------------------------------------------------------------------
# Minting, revoking, and the installation id
# ---------------------------------------------------------------------------


def _cognito_api(monkeypatch: pytest.MonkeyPatch, *, sub: str = USER_SUB) -> API:
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([], sub=sub)))
    return API(username="user@example.com", password="hunter2")


def test_minting_posts_the_installation_with_the_cognito_token(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A key is minted with the Cognito IdToken, for one installation, and its token returned."""
    register_mint(requests_mock)
    api = _cognito_api(monkeypatch)

    token = api.mint_api_key("a" * 64)

    assert token == API_KEY
    request = requests_mock.request_history[0]
    assert request.method == "POST"
    assert request.url == f"{PUBLIC_URL}/keys"
    assert request.headers["authorization"] == f"Bearer {make_id_token([])}"
    assert request.json() == {"installation_id": "a" * 64, "label": "Home Assistant"}


def test_minting_past_the_key_limit_raises_its_own_error(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A 409 `too_many_keys` is told apart from any other failure to mint."""
    register_mint(requests_mock, status_code=409, body=_error("too_many_keys"))

    with pytest.raises(APIKeyLimitError):
        _cognito_api(monkeypatch).mint_api_key("a" * 64)


@pytest.mark.parametrize("status", [400, 401, 500])
def test_any_other_minting_failure_is_a_connection_error(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any, status: int
) -> None:
    """Every other failure to mint is the one error a form can offer to retry."""
    register_mint(requests_mock, status_code=status, body={"error": "x"})

    with pytest.raises(APIConnectionError):
        _cognito_api(monkeypatch).mint_api_key("a" * 64)


def test_a_network_failure_while_minting_is_a_connection_error(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """An unreachable layer while minting is reported like any other failure to mint."""
    requests_mock.post(f"{PUBLIC_URL}/keys", exc=requests.exceptions.ConnectionError)

    with pytest.raises(APIConnectionError):
        _cognito_api(monkeypatch).mint_api_key("a" * 64)


def test_a_refused_cognito_token_is_renewed_before_minting_again(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A 401 on minting drops the IdToken, so the next attempt signs in afresh."""
    register_mint(requests_mock, status_code=401, body={"error": "invalid_token"})
    api = _cognito_api(monkeypatch)

    with pytest.raises(APIConnectionError):
        api.mint_api_key("a" * 64)

    assert api._session.tokens == {}  # noqa: SLF001


def test_the_user_sub_is_read_from_the_id_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Cognito `sub` is the one the IdToken of this session carries."""
    assert (
        _cognito_api(monkeypatch, sub="sub-under-test").user_sub() == "sub-under-test"
    )


def test_the_installation_id_is_stable_per_user_and_instance() -> None:
    """The same instance and user give one id; another user gives another."""
    first = installation_id("instance-1", "sub-1")

    assert first == installation_id("instance-1", "sub-1")
    assert first != installation_id("instance-1", "sub-2")
    assert first != installation_id("instance-2", "sub-1")
    assert "instance-1" not in first
    assert len(first) == 64


def test_revoking_deletes_the_key_in_use(requests_mock: Any) -> None:
    """Revoking calls `DELETE /keys/self` with the key being revoked."""
    register_revoke(requests_mock)

    _public().revoke_api_key()

    request = requests_mock.request_history[0]
    assert (request.method, request.url) == ("DELETE", f"{PUBLIC_URL}/keys/self")
    assert request.headers["authorization"] == f"Bearer {API_KEY}"


def test_a_failed_revocation_raises(requests_mock: Any) -> None:
    """A revocation the layer did not confirm raises, for the caller to report."""
    register_revoke(requests_mock, status_code=500)

    with pytest.raises(APIConnectionError):
        _public().revoke_api_key()


def test_the_public_layer_is_on_the_environment_host() -> None:
    """The public client talks to the same host as arch 2.0, under `/public/v1`."""
    assert _public().base_url == BASE_URL
