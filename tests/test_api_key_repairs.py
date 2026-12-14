"""
The repairs of the public layer: moving a password entry onto a key, and the domain repair of a key entry.

Covers: the switch fix flow and its aborts, what the user's entities keep
through it, and the domain re-selection made with the key alone.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from botocore.exceptions import ClientError, EndpointConnectionError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)

from custom_components.radoff.api import PublicAPI
from custom_components.radoff.const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ISSUE_DOMAIN_ACCESS_DENIED,
    ISSUE_SWITCH_TO_API_KEY,
)

from .conftest import (
    API_KEY,
    PUBLIC_URL,
    auth_result,
    load_devices_fixture,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_mint,
    register_public_domains,
)

DOMAIN_PREFIX = "home1234"


def _password_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        unique_id="user@example.com",
        data={
            "username": "user@example.com",
            CONF_PASSWORD: "hunter2",
            CONF_DOMAIN_PREFIX: DOMAIN_PREFIX,
            CONF_AUTH_MODE: AUTH_MODE_PASSWORD,
        },
        options={CONF_INDEX: True},
    )


async def _loaded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _start(
    hass: HomeAssistant, client: TestClient, issue: str, entry: MockConfigEntry
) -> Any:
    issue_id = f"{issue}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    return await start_repair_fix_flow(client, DOMAIN, issue_id)


async def _configure(client: TestClient, flow_id: str, user_input: Any) -> Any:
    return await process_repair_fix_flow(client, flow_id, user_input)


def _switch_issue(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_SWITCH_TO_API_KEY}_{entry.entry_id}"
    )


def _snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, tuple]:
    """Return what the user sees of each entity: id, state and its statistics shape."""
    registry = er.async_get(hass)
    snapshot = {}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        state = hass.states.get(entity.entity_id)
        snapshot[entity.unique_id] = (
            entity.entity_id,
            state.state if state else None,
            state.attributes.get("unit_of_measurement") if state else None,
            state.attributes.get("device_class") if state else None,
            state.attributes.get("state_class") if state else None,
        )
    return snapshot


# ---------------------------------------------------------------------------
# Switching a password entry onto a key
# ---------------------------------------------------------------------------


async def test_the_switch_keeps_every_entity_as_it_was(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """Moving onto a key keeps each entity's id, state, unit, device and state class."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    devices = load_devices_fixture("devices_one_device.json")
    register_devices(requests_mock, devices)
    entry = _password_entry()
    await _loaded(hass, entry)
    before = _snapshot(hass, entry)
    assert before

    register_devices(requests_mock, devices, public=True)
    register_mint(requests_mock)
    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    assert result["step_id"] == "confirm"
    result = await _configure(repairs_client, result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_API_KEY
    assert entry.data[CONF_API_KEY] == API_KEY
    assert CONF_PASSWORD not in entry.data
    assert _switch_issue(hass, entry) is None
    assert _snapshot(hass, entry) == before


async def test_the_switch_reloads_the_entry_once(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """The switch costs one setup on the key, which keeps a new key within its burst."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    devices = load_devices_fixture("devices_one_device.json")
    register_devices(requests_mock, devices)
    register_devices(requests_mock, devices, public=True)
    register_mint(requests_mock)
    entry = _password_entry()
    await _loaded(hass, entry)
    requests_mock.reset_mock()

    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    await _configure(repairs_client, result["flow_id"], {})
    await hass.async_block_till_done()

    device_polls = [
        r for r in requests_mock.request_history if r.path.endswith("/devices")
    ]
    assert len(device_polls) == 1


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (
            HTTPStatus.CONFLICT,
            load_fixture("public/errors/too_many_keys.json"),
            "too_many_keys",
        ),
        (HTTPStatus.BAD_GATEWAY, {}, "cannot_connect"),
    ],
)
async def test_a_failed_mint_keeps_the_password_and_the_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    status: int,
    body: dict[str, Any],
    reason: str,
    repairs_client: TestClient,
) -> None:
    """A key that cannot be minted leaves the entry on its password, with the repair still open."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_mint(requests_mock, status_code=status, body=body)
    entry = _password_entry()
    await _loaded(hass, entry)
    before = dict(entry.data)

    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    result = await _configure(repairs_client, result["flow_id"], {})

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == reason
    assert dict(entry.data) == before
    assert _switch_issue(hass, entry) is not None


async def test_a_stored_password_no_longer_valid_starts_a_reauth(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """A rejected stored password aborts the switch and opens re-auth, which switches too."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _password_entry()
    await _loaded(hass, entry)

    patch_authenticate_user(
        monkeypatch,
        exception=ClientError(
            {"Error": {"Code": "NotAuthorizedException"}}, "InitiateAuth"
        ),
    )
    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    result = await _configure(repairs_client, result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "invalid_auth"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert _switch_issue(hass, entry) is not None


async def test_an_unreachable_login_keeps_the_password_and_the_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """A Cognito that cannot be reached aborts the switch as cannot_connect, with the entry untouched."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _password_entry()
    await _loaded(hass, entry)
    before = dict(entry.data)

    patch_authenticate_user(
        monkeypatch, exception=EndpointConnectionError(endpoint_url="unreachable")
    )
    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    result = await _configure(repairs_client, result["flow_id"], {})

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert dict(entry.data) == before
    assert _switch_issue(hass, entry) is not None


async def test_an_unexpected_failure_aborts_the_switch_cleanly(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """A failure nobody classified ends the switch as unknown, with the entry untouched."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _password_entry()
    await _loaded(hass, entry)
    before = dict(entry.data)

    patch_authenticate_user(
        monkeypatch,
        exception=ClientError(
            {"Error": {"Code": "InternalErrorException"}}, "InitiateAuth"
        ),
    )
    result = await _start(hass, repairs_client, ISSUE_SWITCH_TO_API_KEY, entry)
    result = await _configure(repairs_client, result["flow_id"], {})

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unknown"
    assert dict(entry.data) == before


async def test_the_switch_aborts_when_the_entry_is_gone(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """A switch opened for an entry removed meanwhile aborts instead of raising."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _password_entry()
    await _loaded(hass, entry)

    issue_id = f"{ISSUE_SWITCH_TO_API_KEY}_{entry.entry_id}"
    await hass.config_entries.async_remove(entry.entry_id)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SWITCH_TO_API_KEY,
    )
    result = await start_repair_fix_flow(repairs_client, DOMAIN, issue_id)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "entry_not_found"


# ---------------------------------------------------------------------------
# The domain repair of a key entry
# ---------------------------------------------------------------------------


def _key_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        unique_id="user@example.com",
        data={
            "username": "user@example.com",
            CONF_DOMAIN_PREFIX: "lost-domain",
            CONF_AUTH_MODE: AUTH_MODE_API_KEY,
            CONF_API_KEY: API_KEY,
        },
        options={CONF_INDEX: True},
    )


async def _refused_key_entry(
    hass: HomeAssistant, requests_mock: Any
) -> MockConfigEntry:
    register_devices(
        requests_mock,
        load_fixture("public/errors/foreign_domain.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    entry = _key_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_a_key_entry_reselects_its_domain_with_the_key(
    hass: HomeAssistant, requests_mock: Any, repairs_client: TestClient
) -> None:
    """A key entry refused its domain picks a new one through the key, with no password."""
    entry = await _refused_key_entry(hass, requests_mock)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    register_public_domains(requests_mock, load_fixture("domains_single.json"))
    register_devices(
        requests_mock, load_devices_fixture("devices_one_device.json"), public=True
    )

    result = await _start(hass, repairs_client, ISSUE_DOMAIN_ACCESS_DENIED, entry)
    result = await _configure(repairs_client, result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_DOMAIN_PREFIX] == DOMAIN_PREFIX
    assert entry.state is ConfigEntryState.LOADED


async def test_a_revoked_key_in_the_domain_repair_starts_a_reauth(
    hass: HomeAssistant, requests_mock: Any, repairs_client: TestClient
) -> None:
    """A key refused while listing domains keeps the repair and opens re-auth."""
    entry = await _refused_key_entry(hass, requests_mock)
    requests_mock.get(
        f"{PUBLIC_URL}/user/me/domains",
        status_code=HTTPStatus.UNAUTHORIZED,
        json=load_fixture("public/errors/invalid_token.json"),
    )

    result = await _start(hass, repairs_client, ISSUE_DOMAIN_ACCESS_DENIED, entry)
    result = await _configure(repairs_client, result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "invalid_auth"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_DOMAIN_ACCESS_DENIED}_{entry.entry_id}"
    )


async def test_an_unreachable_layer_in_the_domain_repair_keeps_the_repair(
    hass: HomeAssistant, requests_mock: Any, repairs_client: TestClient
) -> None:
    """A public layer that answers with a 500 aborts the domain repair as cannot_connect."""
    entry = await _refused_key_entry(hass, requests_mock)
    requests_mock.get(
        f"{PUBLIC_URL}/user/me/domains",
        status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        json=load_fixture("public/errors/server_error.json"),
    )

    result = await _start(hass, repairs_client, ISSUE_DOMAIN_ACCESS_DENIED, entry)
    result = await _configure(repairs_client, result["flow_id"], {})

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert CONF_DOMAIN_PREFIX in entry.data
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_DOMAIN_ACCESS_DENIED}_{entry.entry_id}"
    )


async def test_an_unexpected_failure_in_the_domain_repair_of_a_key_entry_keeps_the_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    repairs_client: TestClient,
) -> None:
    """A failure nobody classified aborts the domain repair as unknown and leaves the issue open."""
    entry = await _refused_key_entry(hass, requests_mock)

    def _boom(*_a: Any, **_k: Any) -> None:
        msg = "unclassified"
        raise RuntimeError(msg)

    monkeypatch.setattr(PublicAPI, "list_domains", _boom)

    result = await _start(hass, repairs_client, ISSUE_DOMAIN_ACCESS_DENIED, entry)
    result = await _configure(repairs_client, result["flow_id"], {})

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unknown"
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_DOMAIN_ACCESS_DENIED}_{entry.entry_id}"
    )
