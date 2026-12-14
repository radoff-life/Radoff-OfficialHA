"""
The flows that mint an API key: setup, re-auth, and the options reload.

Covers: the key minted after the domain choice, what a failed mint shows, the
environment without the public layer, re-auth rotating or converting, and the
reload an options change or a re-auth triggers, and the re-auth errors up to
their recovery.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import instance_id
from pytest_homeassistant.common import MockConfigEntry

from custom_components.radoff.api import installation_id
from custom_components.radoff.const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)

from .conftest import (
    API_KEY,
    PUBLIC_URL,
    USER_SUB,
    auth_result,
    load_devices_fixture,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_domains,
    register_mint,
)

USER_INPUT = {"username": "user@example.com", "password": "hunter2"}
NEW_PASSWORD = "correct-horse"


def _login(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))


def _mints(requests_mock: Any) -> list[Any]:
    return [
        r
        for r in requests_mock.request_history
        if r.method == "POST" and r.url == f"{PUBLIC_URL}/keys"
    ]


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)


# ---------------------------------------------------------------------------
# A new entry
# ---------------------------------------------------------------------------


async def test_a_new_entry_holds_a_key_and_no_password(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """After the domain choice a key is minted, and the entry keeps it instead of the password."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)

    result = await _start(hass)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"] == {
        "username": USER_INPUT["username"],
        CONF_DOMAIN_PREFIX: "home1234",
        CONF_AUTH_MODE: AUTH_MODE_API_KEY,
        CONF_API_KEY: API_KEY,
    }
    expected_id = installation_id(await instance_id.async_get(hass), USER_SUB)
    assert [m.json()["installation_id"] for m in _mints(requests_mock)] == [expected_id]


async def test_the_key_is_minted_after_the_no_device_warning_too(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Confirming the no-device warning mints the key and creates a key-only entry."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_fixture("devices_empty.json"))
    register_devices(requests_mock, load_fixture("devices_empty.json"), public=True)
    register_mint(requests_mock)

    result = await _start(hass)
    assert result["step_id"] == "no_supported_devices"
    assert _mints(requests_mock) == []

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"][CONF_API_KEY] == API_KEY
    assert CONF_PASSWORD not in result["data"]


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (
            HTTPStatus.CONFLICT,
            load_fixture("public/errors/too_many_keys.json"),
            "too_many_keys",
        ),
        (
            HTTPStatus.INTERNAL_SERVER_ERROR,
            load_fixture("public/errors/server_error.json"),
            "cannot_connect",
        ),
    ],
)
async def test_a_failed_mint_shows_an_error_and_creates_nothing(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    status: int,
    body: dict[str, Any],
    error: str,
) -> None:
    """A key that cannot be minted is an error on the form, never a password entry."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_multi.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_mint(requests_mock, status_code=status, body=body)

    result = await _start(hass)
    assert result["step_id"] == "domain"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DOMAIN_PREFIX: "home1234"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "domain"
    assert result["errors"] == {"base": error}
    assert hass.config_entries.async_entries(DOMAIN) == []


async def test_a_failed_mint_can_be_retried_from_the_same_form(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """After a failed mint, submitting the form again mints and creates the entry."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR, body={})

    result = await _start(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}

    register_mint(requests_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"][CONF_API_KEY] == API_KEY


@pytest.mark.parametrize(
    ("step", "domains", "devices", "answer"),
    [
        ("user", "domains_single.json", "devices_one_device.json", USER_INPUT),
        (
            "domain",
            "domains_multi.json",
            "devices_one_device.json",
            {CONF_DOMAIN_PREFIX: "home1234"},
        ),
        ("no_supported_devices", "domains_single.json", "devices_empty.json", {}),
    ],
    ids=["user", "domain", "no_supported_devices"],
)
async def test_a_failed_mint_is_retried_from_the_form_that_led_to_it(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    step: str,
    domains: str,
    devices: str,
    answer: dict[str, Any],
) -> None:
    """A mint that fails keeps the form that led to it, and submitting it again creates the entry."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture(domains))
    register_devices(requests_mock, load_devices_fixture(devices))
    register_devices(requests_mock, load_devices_fixture(devices), public=True)
    register_mint(requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR, body={})
    result = await _start(hass)
    if step != "user":
        assert result["step_id"] == step
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], answer
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == {"base": "cannot_connect"}
    assert hass.config_entries.async_entries(DOMAIN) == []

    register_mint(requests_mock)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], answer)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"][CONF_API_KEY] == API_KEY


async def test_an_unexpected_failure_while_minting_is_retried_from_the_form(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A mint that fails in a way nobody classified shows `unknown`, and a retry creates the entry."""
    patch_authenticate_user(monkeypatch, result=auth_result("not-an-id-token"))
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)

    result = await _start(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected exception while creating the API key" in caplog.text
    assert _mints(requests_mock) == []

    _login(monkeypatch)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"][CONF_API_KEY] == API_KEY


async def test_without_the_public_layer_a_new_entry_keeps_the_password(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Where the public layer does not exist, the entry is a password one and no key is minted."""
    monkeypatch.setattr("custom_components.radoff.const.PUBLIC_API_HOSTS", frozenset())
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))

    result = await _start(hass)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "user@example.com"
    assert result["data"] == {
        **USER_INPUT,
        CONF_DOMAIN_PREFIX: "home1234",
        CONF_AUTH_MODE: AUTH_MODE_PASSWORD,
    }
    assert _mints(requests_mock) == []


# ---------------------------------------------------------------------------
# Re-auth
# ---------------------------------------------------------------------------


def _api_key_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        unique_id="user@example.com",
        data={
            "username": "user@example.com",
            CONF_DOMAIN_PREFIX: "home1234",
            CONF_AUTH_MODE: AUTH_MODE_API_KEY,
            CONF_API_KEY: "rdf_ffffffffffffffffffffffffffffffff_revoked-key-of-this-suite",
        },
        options={CONF_INDEX: True},
    )


def _password_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        unique_id="user@example.com",
        data={
            **USER_INPUT,
            CONF_DOMAIN_PREFIX: "home1234",
            CONF_AUTH_MODE: AUTH_MODE_PASSWORD,
        },
        options={CONF_INDEX: True},
    )


async def _reauth(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: NEW_PASSWORD}
    )
    await hass.async_block_till_done()
    return result


async def test_reauth_of_a_failed_key_entry_mints_a_new_key_and_reloads(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """An entry whose key was revoked at startup re-auths onto a new key and loads."""
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_token.json"),
        status_code=HTTPStatus.UNAUTHORIZED,
        public=True,
    )
    entry = _api_key_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR

    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)

    result = await _reauth(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == API_KEY
    assert CONF_PASSWORD not in entry.data
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_converts_a_password_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Re-auth of a password entry ends on a key, with no password kept."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)
    entry = _password_entry()
    entry.add_to_hass(hass)

    result = await _reauth(hass, entry)

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_API_KEY
    assert entry.data[CONF_API_KEY] == API_KEY
    assert CONF_PASSWORD not in entry.data


async def test_a_failed_mint_in_reauth_still_saves_a_password_entrys_password(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A password entry whose key cannot be minted keeps working on the new password."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_mint(requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR, body={})
    entry = _password_entry()
    entry.add_to_hass(hass)

    result = await _reauth(hass, entry)

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_PASSWORD
    assert entry.data[CONF_PASSWORD] == NEW_PASSWORD


async def test_a_failed_mint_in_reauth_of_a_key_entry_is_a_form_error(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A key entry whose new key cannot be minted stays on the form, unchanged."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_mint(
        requests_mock,
        status_code=HTTPStatus.CONFLICT,
        body=load_fixture("public/errors/too_many_keys.json"),
    )
    entry = _api_key_entry()
    entry.add_to_hass(hass)
    before = dict(entry.data)

    result = await _reauth(hass, entry)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "too_many_keys"}
    assert dict(entry.data) == before


async def test_reauth_without_the_public_layer_drops_the_old_key(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A key entry re-authenticated where the layer is gone keeps the password, not the dead key."""
    monkeypatch.setattr("custom_components.radoff.const.PUBLIC_API_HOSTS", frozenset())
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _api_key_entry()
    entry.add_to_hass(hass)

    result = await _reauth(hass, entry)

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_PASSWORD
    assert entry.data[CONF_PASSWORD] == NEW_PASSWORD
    assert CONF_API_KEY not in entry.data


_LOGIN_FAILURES = [
    (EndpointConnectionError(endpoint_url="unreachable"), "cannot_connect"),
    (
        ClientError({"Error": {"Code": "NotAuthorizedException"}}, "InitiateAuth"),
        "invalid_auth",
    ),
    (
        ClientError({"Error": {"Code": "InternalErrorException"}}, "InitiateAuth"),
        "unknown",
    ),
]


@pytest.mark.parametrize(
    ("failure", "error"),
    _LOGIN_FAILURES,
    ids=["cannot_connect", "invalid_auth", "unknown"],
)
async def test_each_reauth_error_clears_when_the_next_try_works(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    failure: Exception,
    error: str,
) -> None:
    """A failed re-auth keeps the entry as it was, and a working retry ends the flow on a key."""
    patch_authenticate_user(monkeypatch, exception=failure)
    entry = _password_entry()
    entry.add_to_hass(hass)
    before = dict(entry.data)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: NEW_PASSWORD}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": error}
    assert dict(entry.data) == before

    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: NEW_PASSWORD}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == API_KEY
    assert entry.unique_id == "user@example.com"


async def test_reauth_aborts_on_an_unsupported_challenge(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Cognito challenge this integration cannot complete aborts the re-auth, with its own reason, and leaves the entry as it was."""
    patch_authenticate_user(
        monkeypatch,
        result={"ChallengeName": "NEW_PASSWORD_REQUIRED", "ChallengeParameters": {}},
    )
    entry = _password_entry()
    entry.add_to_hass(hass)
    before = dict(entry.data)

    result = await _reauth(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_unsupported_challenge"
    assert dict(entry.data) == before


async def test_a_failed_mint_in_reauth_of_a_key_entry_clears_when_the_next_try_works(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A key entry whose mint failed stays on the form, and the next try replaces its key."""
    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR, body={})
    entry = _api_key_entry()
    entry.add_to_hass(hass)

    result = await _reauth(hass, entry)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    register_mint(requests_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: NEW_PASSWORD}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == API_KEY


async def test_reauth_of_a_loaded_key_entry_after_a_revocation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A key revoked while polling opens re-auth, which loads the entry on a new key."""
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    entry = _api_key_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_token.json"),
        status_code=HTTPStatus.UNAUTHORIZED,
        public=True,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]

    _login(monkeypatch)
    register_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    register_mint(requests_mock)
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_PASSWORD: NEW_PASSWORD}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == API_KEY
    assert entry.state is ConfigEntryState.LOADED


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


async def test_changing_an_option_reloads_the_entry(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """Saving the options reloads the entry, so the new interval is the one polled at."""
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )
    entry = _api_key_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 600, CONF_INDEX: True}
    )
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.update_interval.total_seconds() == 600
