"""
The two diagnostic entities every device gets: its cloud connection and the
time of its last data, under the identifiers raelix's 2.0.x gave them.

Covers: a 2.0.1 registry, entity category, availability while disconnected,
an unknown status, the last timestamp kept across polls and restarts.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.radoff.const import CONF_INDEX, DOMAIN

from .conftest import (
    REGISTRY_RAELIX_2_0_1,
    auth_result,
    load_devices_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    seed_released_registry,
)

CONNECTION = "binary_sensor.living_room_cloud_connection"
LAST_DATA = "sensor.living_room_last_data_received"


async def _setup(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    payload: dict[str, Any],
    *,
    registry_fixture: Any = None,
) -> MockConfigEntry:
    """Set one entry up against `payload`, over a seeded registry if one is given."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, payload)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    if registry_fixture is not None:
        seed_released_registry(hass, entry, registry_fixture=registry_fixture)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _repoll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Run one more coordinator cycle against whatever is registered now."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _shown(timestamp: str) -> str:
    """The state a timestamp sensor shows for `timestamp`: UTC, to the second."""
    parsed = dt_util.parse_datetime(timestamp)
    assert parsed is not None
    return dt_util.as_utc(parsed).replace(microsecond=0).isoformat()


async def test_a_raelix_2_0_1_installation_gets_both_entities_back(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The two entities raelix 2.0.1 left are live again under their own `entity_id`."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["serial_number"] = "EE33FF"
    payload["devices"][0]["name"] = "Soggiorno"

    await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        payload,
        registry_fixture=REGISTRY_RAELIX_2_0_1,
    )

    connection = hass.states.get("binary_sensor.soggiorno_connessione_cloud")
    assert connection is not None
    assert connection.state == "on"
    last_data = hass.states.get("sensor.soggiorno_ultimi_dati_ricevuti")
    assert last_data is not None
    assert last_data.state == _shown(payload["devices"][0]["telemetry"]["timestamp"])
    assert hass.states.get("binary_sensor.soggiorno_connessione_cloud_2") is None
    assert hass.states.get("sensor.soggiorno_ultimi_dati_ricevuti_2") is None


@pytest.mark.parametrize("serial", ["A1B2C3", "D4E5F6"], ids=["nowplus", "sense"])
async def test_every_device_has_both_entities_as_diagnostics(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    serial: str,
) -> None:
    """Each Now+ and Sense gets the two entities, in the diagnostic category."""
    await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture("devices_page.json"),
    )

    registry = er.async_get(hass)
    for platform, field in (
        ("binary_sensor", "cloud_connection"),
        ("sensor", "last_data_received"),
    ):
        entity_id = registry.async_get_entity_id(
            platform, DOMAIN, f"{DOMAIN}-{serial}-{field}"
        )
        assert entity_id is not None, field
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.entity_category is EntityCategory.DIAGNOSTIC


async def test_a_disconnected_device_keeps_both_entities_available(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Disconnected: connection `off`, last data shown, temperature unavailable."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["connection_status"] = "disconnected"

    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    assert hass.states.get(CONNECTION).state == "off"
    assert hass.states.get(LAST_DATA).state == _shown(
        payload["devices"][0]["telemetry"]["timestamp"]
    )
    assert hass.states.get("sensor.living_room_temperature").state == "unavailable"


@pytest.mark.parametrize("connection_status", ["evaporated", None])
async def test_an_unrecognised_connection_status_is_unknown(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    connection_status: str | None,
) -> None:
    """A status outside the known two, or none, leaves the connection `unknown`."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["connection_status"] = connection_status

    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    assert hass.states.get(CONNECTION).state == "unknown"


async def test_a_poll_without_telemetry_keeps_the_last_timestamp(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll that carries no telemetry leaves the last data received where it was."""
    payload = load_devices_fixture("devices_one_device.json")
    entry = await _setup(
        hass, monkeypatch, requests_mock, config_entry_v3_data, payload
    )
    shown = _shown(payload["devices"][0]["telemetry"]["timestamp"])
    assert hass.states.get(LAST_DATA).state == shown

    register_devices(requests_mock, load_devices_fixture("devices_no_telemetry.json"))
    await _repoll(hass, entry)

    assert hass.states.get(LAST_DATA).state == shown


async def test_a_restart_restores_the_last_timestamp(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A restart with no telemetry in the first poll shows the timestamp from before."""
    restored = "2026-09-07T08:15:00+00:00"
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(LAST_DATA, restored),
                {
                    "native_value": {
                        "__type": "<class 'datetime.datetime'>",
                        "isoformat": restored,
                    },
                    "native_unit_of_measurement": None,
                },
            ),
        ),
    )

    await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture("devices_no_telemetry.json"),
    )

    assert hass.states.get(LAST_DATA).state == restored


async def test_a_failed_poll_makes_both_entities_unavailable(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll that fails as a whole takes both entities down."""
    entry = await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture("devices_one_device.json"),
    )

    register_devices(
        requests_mock, {"message": "Internal Server Error"}, status_code=500
    )
    await _repoll(hass, entry)

    assert hass.states.get(CONNECTION).state == "unavailable"
    assert hass.states.get(LAST_DATA).state == "unavailable"
