"""
Devices that join an entry after setup, picked up by the next poll.

Covers: entities of a new device without a reload, a schema loaded for a new
type and retried hourly after a failure, and the types still left out.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.radoff.const import DOMAIN, SCHEMA_RETRY_SECONDS

from .conftest import (
    auth_result,
    load_devices_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_measures_ranges,
)

NOWPLUS_SERIAL = "SER-0000-0001"
SENSE_SERIAL = "SNS-0000-0001"
CITY_SERIAL = "C0FFEE"


def _payload(*extra: dict[str, Any]) -> dict[str, Any]:
    """Return the one-Now+ page with `extra` devices appended to it."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"].extend(extra)
    payload["pagination"]["total"] = len(payload["devices"])
    return payload


def _sense() -> dict[str, Any]:
    return load_devices_fixture("devices_sense.json")["devices"][0]


def _city() -> dict[str, Any]:
    payload = load_devices_fixture("devices_unsupported_type.json")
    return next(d for d in payload["devices"] if d["serial_number"] == CITY_SERIAL)


async def _setup_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    payload: dict[str, Any],
) -> MockConfigEntry:
    register_devices(requests_mock, payload)
    patch_authenticate_user(
        monkeypatch,
        # A token outliving the hour the tests skip, so no Cognito refresh runs.
        result=auth_result(
            make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"]),
            expires_in=4 * SCHEMA_RETRY_SECONDS,
        ),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _repoll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _entity_ids_of(
    hass: HomeAssistant, entry: MockConfigEntry, serial: str
) -> set[str]:
    """Return the entity_ids registered for one device of the entry."""
    return {
        entity.entity_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if entity.unique_id.startswith(f"{DOMAIN}-{serial}-")
    }


def _schema_requests(requests_mock: Any, device_type: str) -> int:
    return sum(
        1
        for request in requests_mock.request_history
        if urlsplit(request.url).path == "/analytics/measures-ranges"
        and request.qs.get("device_type") == [device_type]
    )


async def test_new_device_appears_without_reload(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense that joins a Now+ entry gets its sensors and its connection entity on the next poll, same coordinator."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )
    coordinator = entry.runtime_data
    assert not _entity_ids_of(hass, entry, SENSE_SERIAL)

    register_devices(requests_mock, _payload(_sense()))
    await _repoll(hass, entry)

    sense_entities = _entity_ids_of(hass, entry, SENSE_SERIAL)
    unique_ids = {
        er.async_get(hass).async_get(entity_id).unique_id
        for entity_id in sense_entities
    }
    assert {
        f"{DOMAIN}-{SENSE_SERIAL}-radon_bqm3",
        f"{DOMAIN}-{SENSE_SERIAL}-cloud_connection",
        f"{DOMAIN}-{SENSE_SERIAL}-last_data_received",
    } <= unique_ids
    registry = er.async_get(hass)
    assert all(
        hass.states.get(entity_id) is not None
        for entity_id in sense_entities
        if not registry.async_get(entity_id).disabled
    )
    assert entry.runtime_data is coordinator
    assert _schema_requests(requests_mock, "sense") == 1


async def test_first_device_of_an_entry_set_up_with_none_appears_without_reload(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Now+ added to a domain that had no supported device gets its entities on the next poll."""
    entry = await _setup_entry(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture("devices_empty.json"),
    )
    coordinator = entry.runtime_data
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []

    register_devices(requests_mock, _payload())
    await _repoll(hass, entry)

    unique_ids = {
        er.async_get(hass).async_get(entity_id).unique_id
        for entity_id in _entity_ids_of(hass, entry, NOWPLUS_SERIAL)
    }
    assert {
        f"{DOMAIN}-{NOWPLUS_SERIAL}-cloud_connection",
        f"{DOMAIN}-{NOWPLUS_SERIAL}-last_data_received",
    } <= unique_ids
    assert entry.runtime_data is coordinator
    assert _schema_requests(requests_mock, "nowplus") == 1


async def test_device_back_after_a_missed_poll_is_not_duplicated(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A device that skips one poll and comes back keeps its entities and adds none."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload(_sense())
    )
    before = _entity_ids_of(hass, entry, SENSE_SERIAL)
    assert before

    register_devices(requests_mock, _payload())
    await _repoll(hass, entry)
    register_devices(requests_mock, _payload(_sense()))
    with caplog.at_level(logging.ERROR):
        await _repoll(hass, entry)

    assert _entity_ids_of(hass, entry, SENSE_SERIAL) == before
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_device_removed_by_the_user_comes_back_with_its_entities(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    hass_ws_client: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A device removed from its page while out of the poll gets its entities back, same unique_ids, when it returns."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload(_sense())
    )
    registry = er.async_get(hass)
    before = {
        registry.async_get(entity_id).unique_id
        for entity_id in _entity_ids_of(hass, entry, SENSE_SERIAL)
    }
    assert before

    register_devices(requests_mock, _payload())
    await _repoll(hass, entry)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SENSE_SERIAL), entry.entry_id
    )
    assert device is not None
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device.id}
    )
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert not _entity_ids_of(hass, entry, SENSE_SERIAL)

    register_devices(requests_mock, _payload(_sense()))
    with caplog.at_level(logging.ERROR):
        await _repoll(hass, entry)

    after = {
        registry.async_get(entity_id).unique_id
        for entity_id in _entity_ids_of(hass, entry, SENSE_SERIAL)
    }
    assert after == before
    assert all(
        hass.states.get(entity_id) is not None
        for entity_id in _entity_ids_of(hass, entry, SENSE_SERIAL)
        if not registry.async_get(entity_id).disabled
    )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_schema_failure_for_a_new_type_retries_after_an_hour(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    freezer: Any,
) -> None:
    """A new type whose schema fails is asked for again only after an hour, then gets its entities."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )

    register_devices(requests_mock, _payload(_sense()), with_schema=False)
    register_measures_ranges(
        requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )
    await _repoll(hass, entry)
    freezer.tick(SCHEMA_RETRY_SECONDS - 60)
    await _repoll(hass, entry)
    await _repoll(hass, entry)

    assert _schema_requests(requests_mock, "sense") == 1
    assert not _entity_ids_of(hass, entry, SENSE_SERIAL)

    register_measures_ranges(requests_mock)
    freezer.tick(60)
    # Runs the scheduled poll: the event loop's clock is not the frozen one.
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=SCHEMA_RETRY_SECONDS)
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _schema_requests(requests_mock, "sense") == 2
    assert _entity_ids_of(hass, entry, SENSE_SERIAL)


async def test_schema_failure_logs_one_warning(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A schema failing across polls and an hourly retry writes one coordinator WARNING naming the type, and no client WARNING."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )
    register_devices(requests_mock, _payload(_sense()), with_schema=False)
    register_measures_ranges(
        requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff"):
        await _repoll(hass, entry)
        await _repoll(hass, entry)
        freezer.tick(SCHEMA_RETRY_SECONDS)
        await _repoll(hass, entry)

    def _warnings(logger: str) -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == logger and record.levelno == logging.WARNING
        ]

    assert _schema_requests(requests_mock, "sense") == 2
    coordinator_warnings = _warnings("custom_components.radoff.coordinator")
    assert len(coordinator_warnings) == 1
    assert "measurement schema of device type 'sense'" in coordinator_warnings[0]
    assert not _warnings("custom_components.radoff.api.client")


async def test_a_type_that_leaves_ends_the_warning_series(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A type whose schema failed, then left the account, writes a new WARNING when it comes back and fails again."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )
    register_measures_ranges(
        requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff"):
        register_devices(requests_mock, _payload(_sense()), with_schema=False)
        await _repoll(hass, entry)
        register_devices(requests_mock, _payload(), with_schema=False)
        await _repoll(hass, entry)
        freezer.tick(SCHEMA_RETRY_SECONDS)
        register_devices(requests_mock, _payload(_sense()), with_schema=False)
        await _repoll(hass, entry)

    coordinator_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.radoff.coordinator"
        and record.levelno == logging.WARNING
    ]
    assert _schema_requests(requests_mock, "sense") == 2
    assert len(coordinator_warnings) == 2
    assert all(
        "measurement schema of device type 'sense'" in warning
        for warning in coordinator_warnings
    )


async def test_a_type_back_within_the_hour_waits_for_its_retry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    freezer: Any,
) -> None:
    """A type whose schema failed, left the account and came back within the hour, is not asked for before the hour ends."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )
    register_measures_ranges(
        requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )

    register_devices(requests_mock, _payload(_sense()), with_schema=False)
    await _repoll(hass, entry)
    register_devices(requests_mock, _payload(), with_schema=False)
    await _repoll(hass, entry)
    freezer.tick(SCHEMA_RETRY_SECONDS - 60)
    register_devices(requests_mock, _payload(_sense()), with_schema=False)
    await _repoll(hass, entry)

    assert _schema_requests(requests_mock, "sense") == 1


async def test_unsupported_type_still_creates_no_entities(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device of a left-out type joining after setup gets no entity and no schema request."""
    entry = await _setup_entry(
        hass, monkeypatch, requests_mock, config_entry_v3_data, _payload()
    )

    register_devices(requests_mock, _payload(_city()))
    await _repoll(hass, entry)

    assert not _entity_ids_of(hass, entry, CITY_SERIAL)
    assert _schema_requests(requests_mock, "city") == 0
