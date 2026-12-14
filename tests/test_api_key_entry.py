"""
Config entries on the public layer, and the step that brings VERSION 3 entries to 4.

Covers: the VERSION 4 migration, the transport an entry is polled with, the
password dropped after the first poll with a key, the switch repair, and the
key revoked when the entry is removed.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.radoff import async_migrate_entry
from custom_components.radoff.diagnostics import async_get_config_entry_diagnostics
from custom_components.radoff.const import (
    API_KEY_NOT_READY_GRACE_SECONDS,
    AUTH_MODE_API_KEY,
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ISSUE_API_KEY_NOT_READY,
    ISSUE_SWITCH_TO_API_KEY,
)

from .conftest import (
    API_KEY,
    PUBLIC_URL,
    auth_result,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_revoke,
    seed_released_registry,
)

DOMAIN_PREFIX = "home1234"


def _api_key_data(**extra: Any) -> dict[str, Any]:
    return {
        "username": "user@example.com",
        CONF_DOMAIN_PREFIX: DOMAIN_PREFIX,
        CONF_AUTH_MODE: AUTH_MODE_API_KEY,
        CONF_API_KEY: API_KEY,
        **extra,
    }


def _switch_issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_SWITCH_TO_API_KEY}_{entry.entry_id}"
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# VERSION 3 -> 4
# ---------------------------------------------------------------------------


async def test_an_entry_of_a_later_major_version_is_refused(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """An entry written by a later major version is not loaded, as VERSION 4 is by a VERSION 3 build."""
    assert CONFIG_ENTRY_VERSION == 4
    entry = MockConfigEntry(
        domain=DOMAIN, version=CONFIG_ENTRY_VERSION + 1, data=_api_key_data()
    )

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert requests_mock.request_history == []


async def test_a_v3_entry_becomes_a_password_entry_with_no_request(
    hass: HomeAssistant, requests_mock: Any, config_entry_v3_data: dict[str, Any]
) -> None:
    """VERSION 3 -> 4 marks the entry as a password one and sends nothing."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=config_entry_v3_data)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    assert entry.data == {**config_entry_v3_data, CONF_AUTH_MODE: AUTH_MODE_PASSWORD}
    assert requests_mock.request_history == []


async def test_a_v3_registry_keeps_every_entity_id_through_version_four(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """A released backup, re-keyed by VERSION 3, keeps every identifier through 4."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    seed_released_registry(hass, entry)
    registry = er.async_get(hass)

    # Re-key the registry, then put the entry back at VERSION 3: the state a
    # VERSION 3 installation is found in.
    assert await async_migrate_entry(hass, entry)
    hass.config_entries.async_update_entry(
        entry, data=config_entry_v1_data, version=3, minor_version=1
    )
    at_v3 = {
        e.entity_id: e.unique_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    assert await async_migrate_entry(hass, entry)

    at_v4 = {
        e.entity_id: e.unique_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert entry.version == 4
    assert len(at_v3) == 32
    assert at_v4 == at_v3


async def test_a_v1_entry_reaches_version_four_in_one_pass(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """The whole chain runs at once: VERSION 1 ends at 4 as a password entry."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_PASSWORD
    assert entry.data[CONF_PASSWORD] == config_entry_v1_data[CONF_PASSWORD]


# ---------------------------------------------------------------------------
# Polling with a key
# ---------------------------------------------------------------------------


async def test_an_api_key_entry_polls_the_public_layer_only(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """An `api_key` entry loads from the public layer, with no Cognito login at all."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert requests_mock.request_history
    assert all(r.url.startswith(PUBLIC_URL) for r in requests_mock.request_history)
    assert {r.headers["authorization"] for r in requests_mock.request_history} == {
        f"Bearer {API_KEY}"
    }
    assert hass.states.async_all("sensor")


async def test_the_password_is_dropped_after_the_first_poll_with_a_key(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """A converted entry loses its password once the key has answered, without a reload."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(password="hunter2"),
        options={CONF_INDEX: True},
    )
    setups: list[str] = []
    entry.add_to_hass(hass)
    original = hass.config_entries.async_setup

    async def _counting_setup(entry_id: str, **kwargs: Any) -> bool:
        setups.append(entry_id)
        return await original(entry_id, **kwargs)

    hass.config_entries.async_setup = _counting_setup  # type: ignore[method-assign]
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert CONF_PASSWORD not in entry.data
    assert entry.data[CONF_API_KEY] == API_KEY
    assert setups == [entry.entry_id]


async def test_the_password_stays_when_the_key_has_not_answered(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """A key that fails its first poll leaves the password where it was."""
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_api_key.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(password="hunter2"),
        options={CONF_INDEX: True},
    )

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.data[CONF_PASSWORD] == "hunter2"


# ---------------------------------------------------------------------------
# The switch repair
# ---------------------------------------------------------------------------


async def test_a_password_entry_is_offered_the_switch(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A password entry on an environment with the public layer gets the switch repair."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_fixture("devices_one_device.json"))
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )

    await _setup(hass, entry)

    issue = _switch_issue(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert issue is not None
    assert issue.is_fixable
    assert issue.config_entry_id == entry.entry_id


async def test_no_switch_is_offered_without_the_public_layer(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An environment without the public layer leaves a password entry as it is."""
    monkeypatch.setattr(
        "custom_components.radoff.const.PUBLIC_API_HOSTS", frozenset(), raising=True
    )
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_fixture("devices_one_device.json"))
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert _switch_issue(hass, entry) is None


async def test_an_api_key_entry_clears_the_switch_repair(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """Once an entry runs on a key, a leftover switch repair is gone."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    entry.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_SWITCH_TO_API_KEY}_{entry.entry_id}",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SWITCH_TO_API_KEY,
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _switch_issue(hass, entry) is None


# ---------------------------------------------------------------------------
# Removing an entry
# ---------------------------------------------------------------------------


async def test_removing_an_api_key_entry_revokes_its_key(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """Removing the integration revokes the key it was using."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    register_revoke(requests_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    await _setup(hass, entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    revocations = [r for r in requests_mock.request_history if r.method == "DELETE"]
    assert [r.url for r in revocations] == [f"{PUBLIC_URL}/keys/self"]


async def test_a_failed_revocation_does_not_block_the_removal(
    hass: HomeAssistant, requests_mock: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A revocation that fails still removes the entry, and says the key is left over."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    register_revoke(requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    await _setup(hass, entry)

    result = await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert result == {"require_restart": False}
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    (warning,) = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "revoke" in r.getMessage()
    ]
    assert warning.getMessage() == (
        f"Could not revoke the Radoff API key of the removed entry {entry.entry_id} "
        "(Unable to revoke the Radoff API key (HTTP 500).). "
        "If the key is still active, it counts against the account's limit of "
        "installations: adding Radoff again to this Home Assistant with the same "
        "Radoff account replaces it; otherwise contact Radoff support."
    )


async def test_removing_a_password_entry_sends_nothing(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A password entry holds no key, so its removal revokes nothing."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([])))
    register_devices(requests_mock, load_fixture("devices_one_device.json"))
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    await _setup(hass, entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert not [r for r in requests_mock.request_history if r.method == "DELETE"]


# ---------------------------------------------------------------------------
# A key not active yet
# ---------------------------------------------------------------------------


def _not_ready_issue(
    hass: HomeAssistant, entry: MockConfigEntry
) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_API_KEY_NOT_READY}_{entry.entry_id}"
    )


async def test_a_key_not_ready_is_retried_without_a_repair_at_first(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """A key refused as not yet active retries the setup and raises no repair."""
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_api_key.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=CONFIG_ENTRY_VERSION, data=_api_key_data()
    )

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _not_ready_issue(hass, entry) is None


async def test_a_key_not_ready_for_half_an_hour_raises_a_repair_across_setup_retries(
    hass: HomeAssistant, requests_mock: Any, freezer: Any
) -> None:
    """Thirty minutes of a key not yet active raise the repair, though each retry is a new setup."""
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_api_key.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=CONFIG_ENTRY_VERSION, data=_api_key_data()
    )
    await _setup(hass, entry)

    freezer.tick(API_KEY_NOT_READY_GRACE_SECONDS - 60)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _not_ready_issue(hass, entry) is None

    freezer.tick(120)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    issue = _not_ready_issue(hass, entry)
    assert issue is not None
    assert issue.config_entry_id == entry.entry_id
    assert not issue.is_fixable


async def test_the_first_poll_that_works_clears_the_not_ready_repair(
    hass: HomeAssistant, requests_mock: Any, freezer: Any
) -> None:
    """Once the key answers, the not-ready repair is gone and the clock starts over."""
    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_api_key.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=CONFIG_ENTRY_VERSION, data=_api_key_data()
    )
    await _setup(hass, entry)
    freezer.tick(API_KEY_NOT_READY_GRACE_SECONDS + 60)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _not_ready_issue(hass, entry) is not None

    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _not_ready_issue(hass, entry) is None

    register_devices(
        requests_mock,
        load_fixture("public/errors/invalid_api_key.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _not_ready_issue(hass, entry) is None


async def test_a_waf_block_skips_the_cycle_and_keeps_the_entities(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """A firewall block is a backoff like a 429: the previous readings stay available."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    await _setup(hass, entry)

    register_devices(
        requests_mock,
        load_fixture("public/errors/waf_blocked.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert entry.runtime_data.last_update_success
    assert entry.state is ConfigEntryState.LOADED


async def test_a_403_the_contract_does_not_name_fails_the_cycle_only(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """A gateway 403 fails one cycle and leaves the entry loaded, with no domain repair."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    await _setup(hass, entry)

    register_devices(
        requests_mock,
        load_fixture("public/errors/client_error.json"),
        status_code=HTTPStatus.FORBIDDEN,
        public=True,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert not entry.runtime_data.last_update_success
    assert entry.state is ConfigEntryState.LOADED
    assert not ir.async_get(hass).issues


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


async def test_the_dump_names_the_transport_and_hides_the_key(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """The diagnostics dump says the entry runs on a key, and holds the key back."""
    register_devices(
        requests_mock, load_fixture("devices_one_device.json"), public=True
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data=_api_key_data(),
        options={CONF_INDEX: True},
    )
    await _setup(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["auth_mode"] == AUTH_MODE_API_KEY
    assert diagnostics["entry"]["data"][CONF_API_KEY] == "**REDACTED**"
    assert API_KEY not in str(diagnostics)
