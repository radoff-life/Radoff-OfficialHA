"""
What a device's registry card shows: model, serial, link and area.

Covers: the area derived from the room and building names, and the device
registry entry of a new and of an already registered device.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.radoff.api.models import RadoffDevice
from custom_components.radoff.const import DOMAIN
from custom_components.radoff.entity import suggested_area

from .conftest import (
    auth_result,
    load_devices_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
)

SERIAL = "SER-0000-0001"
SENSE_SERIAL = "SNS-0000-0001"


def _device(room: str | None, building: str | None = "Casa") -> RadoffDevice:
    return RadoffDevice(
        serial_number=SERIAL,
        device_type="nowplus",
        name="Sensor",
        room_name=room,
        building_name=building,
    )


def test_area_is_the_room_name() -> None:
    """A device in a named room, in the only building, takes the room's name as area."""
    assert suggested_area(_device("Bedroom"), {"Casa"}) == "Bedroom"


def test_default_room_gives_no_area() -> None:
    """A device never assigned to a room gets no area, whatever its building."""
    assert suggested_area(_device("Unassigned"), {"Casa"}) is None
    assert suggested_area(_device("Unassigned"), {"Casa", "Ufficio"}) is None


@pytest.mark.parametrize("room", [None, ""])
def test_empty_room_gives_no_area(room: str | None) -> None:
    """A device with no room name gets no area."""
    assert suggested_area(_device(room), {"Casa"}) is None


def test_area_carries_the_building_when_the_entry_has_more_than_one() -> None:
    """With several buildings in the entry the area reads "Building – Room"."""
    area = suggested_area(_device("Cucina", "Casa mare"), {"Casa mare", "Casa monti"})

    assert area == "Casa mare – Cucina"


def test_default_building_is_never_a_prefix() -> None:
    """The default building counts as a building but never prefixes an area."""
    buildings = {"Unassigned", "Casa"}

    assert suggested_area(_device("Cucina", "Unassigned"), buildings) == "Cucina"
    assert suggested_area(_device("Cucina", "Casa"), buildings) == "Casa – Cucina"


def _payload(fixture: str, *placements: tuple[str, str]) -> dict[str, Any]:
    """Return a devices fixture with each device moved to its (building, room)."""
    payload = load_devices_fixture(fixture)
    for device, (building, room) in zip(payload["devices"], placements, strict=True):
        device["building_name"] = building
        device["room_name"] = room
    return payload


async def _setup_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    payload: dict[str, Any],
    *,
    seed_device: bool = False,
) -> MockConfigEntry:
    """Set up an entry against `payload`, optionally with the first device already registered."""
    register_devices(requests_mock, payload)
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    if seed_device:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, payload["devices"][0]["serial_number"])},
            name="Living Room",
            manufacturer="Radoff",
            model="nowplus",
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_device_registry_has_model_serial_and_link(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A new Sense registers its model, serial, firmware, link and room as area."""
    entry = await _setup_entry(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        _payload("devices_sense.json", ("Unassigned", "Bedroom")),
    )

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SENSE_SERIAL), entry.entry_id
    )

    assert device is not None
    assert device.model == "Sense"
    assert device.model_id == "sense"
    assert device.serial_number == SENSE_SERIAL
    assert device.sw_version == "0.3.1"
    assert device.configuration_url == "https://radoff.life/"
    area = ar.async_get(hass).async_get_area(device.area_id)
    assert area is not None
    assert area.name == "Bedroom"


async def test_existing_device_keeps_its_area(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device already in the registry without an area is not given one."""
    entry = await _setup_entry(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        _payload("devices_one_device.json", ("Unassigned", "Bedroom")),
        seed_device=True,
    )

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SERIAL), entry.entry_id
    )

    assert device is not None
    assert device.area_id is None


async def test_areas_of_an_entry_spanning_two_buildings(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An entry with the default building and "Casa" names the "Casa" area after both."""
    entry = await _setup_entry(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        _payload(
            "devices_two_devices.json",
            ("Unassigned", "Bedroom"),
            ("Casa", "Cucina"),
        ),
    )

    assert entry.runtime_data.building_names == {"Unassigned", "Casa"}
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    area_names = {
        serial: areas.async_get_area(
            devices.async_get_device_by_identifier(
                (DOMAIN, serial), entry.entry_id
            ).area_id
        ).name
        for serial in (SERIAL, "SER-0000-0002")
    }
    assert area_names == {SERIAL: "Bedroom", "SER-0000-0002": "Casa – Cucina"}
