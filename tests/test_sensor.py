"""
From payload to entities: what a device's telemetry and schema produce.

Covers: every reading of the nominal fixture, `unique_id` shape, the entity
set a type declares, availability from `connection_status`, attributes, and
a Sense with its radon reading.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from homeassistant.const import UnitOfDensity
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_mock_service,
    mock_restore_cache_with_extra_data,
)

from custom_components.radoff.const import DEFAULT_SCAN_INTERVAL, DOMAIN
from custom_components.radoff.sensor import RADON_STAT_KEYS

from .conftest import (
    BASE_URL,
    auth_result,
    load_fixture,
    load_devices_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_measures_ranges,
)

# The radon entities a Sense gets beside its measures: the statistics and the
# verdict on them.
RADON_KEYS = {*RADON_STAT_KEYS, "radon_above_reference"}

SERIAL = "SER-0000-0001"


@pytest.fixture
async def setup_nominal_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> MockConfigEntry:
    """Set up one config entry against the nominal one-device fixture."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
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


@pytest.mark.parametrize(
    ("entity_id", "expected_state", "expected_unit", "expected_device_class"),
    [
        # tvoc: the response declares `V - Ix`, published verbatim - it is
        # not a concentration, so there is no device class, and that is what
        # makes an arbitrary unit string legal.
        # The released version showed µg/m³ here; the change is deliberate
        # and announced in the README, statistics gap included.
        ("sensor.living_room_vocs", "50.0", "V - Ix", None),
        ("sensor.living_room_co2", "600.0", "ppm", "carbon_dioxide"),
        (
            "sensor.living_room_pm10",
            "10.0",
            UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            "pm10",
        ),
        (
            "sensor.living_room_pm2_5",
            "8.0",
            UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            "pm25",
        ),
        (
            "sensor.living_room_pm1",
            "3.0",
            UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            "pm1",
        ),
        ("sensor.living_room_temperature", "20.9", "°C", "temperature"),
        ("sensor.living_room_humidity", "45.0", "%", "humidity"),
        # Declared in Pa, the unit the API sends. Converting to hPa/mbar is
        # the Home Assistant UI's job.
        ("sensor.living_room_pressure", "101325.0", "Pa", "pressure"),
    ],
)
async def test_nominal_reading_entities(
    setup_nominal_entry: MockConfigEntry,
    hass: HomeAssistant,
    entity_id: str,
    expected_state: str,
    expected_unit: str | None,
    expected_device_class: str | None,
) -> None:
    """Every raw-value entity has the expected state, unit and device class."""
    state = hass.states.get(entity_id)
    assert state is not None, f"missing entity {entity_id}"
    assert state.state == expected_state
    assert state.attributes.get("unit_of_measurement") == expected_unit
    assert state.attributes.get("device_class") == expected_device_class


@pytest.mark.parametrize(
    ("entity_id", "expected_state"),
    [
        ("sensor.living_room_vocs_index", "excellent"),  # 50 <= 100 -> "excellent"
        # 500 < 600 <= 1000 -> the second band, which the API calls "high".
        ("sensor.living_room_co2_index", "high"),
        ("sensor.living_room_pm10_index", "excellent"),  # 10 <= 20 -> "excellent"
        ("sensor.living_room_pm2_5_index", "excellent"),  # 8 <= 16 -> "excellent"
        ("sensor.living_room_pm1_index", "excellent"),  # 3 <= 6 -> "excellent"
        # low <= 18 < 20.9 <= 27 -> "good"; the third band is "high"
        ("sensor.living_room_temperature_index", "good"),
        ("sensor.living_room_humidity_index", "good"),  # 40 < 45 <= 60
    ],
)
async def test_index_entities(
    setup_nominal_entry: MockConfigEntry,
    hass: HomeAssistant,
    entity_id: str,
    expected_state: str,
) -> None:
    """Qualitative *_index siblings report the state their thresholds select."""
    state = hass.states.get(entity_id)
    assert state is not None, f"missing entity {entity_id}"
    assert state.state == expected_state
    assert state.attributes.get("device_class") == "enum"


@pytest.mark.parametrize(
    ("entity_id", "expected_unique_id"),
    [
        ("sensor.living_room_temperature", f"{DOMAIN}-{SERIAL}-internal_temperature"),
        ("sensor.living_room_air_quality", f"{DOMAIN}-{SERIAL}-aqi_value"),
        (
            "sensor.living_room_temperature_index",
            f"{DOMAIN}-{SERIAL}-internal_temperature-index",
        ),
    ],
)
async def test_unique_ids_are_serial_and_field(
    setup_nominal_entry: MockConfigEntry,
    hass: HomeAssistant,
    entity_id: str,
    expected_unique_id: str,
) -> None:
    """`unique_id` is `radoff-{serial_number}-{field}`."""
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)

    assert entry is not None, f"missing entity {entity_id}"
    assert entry.unique_id == expected_unique_id


async def test_no_index_entities_when_generate_index_disabled(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """`generate_index=False` (options) suppresses every *_index sibling entity."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": False},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.living_room_temperature") is not None
    assert hass.states.get("sensor.living_room_temperature_index") is None


async def test_turning_generate_index_off_removes_the_index_entities_and_on_restores_them(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Turning `generate_index` off removes the *_index entities; turning it back on restores them with the same entity_ids and the user's name."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)

    def entry_entities(*, index: bool) -> dict[str, str]:
        return {
            e.unique_id: e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if e.unique_id.endswith("-index") == index
        }

    index_entities = entry_entities(index=True)
    assert index_entities
    raw_entities = entry_entities(index=False)

    renamed_unique_id, old_entity_id = next(iter(index_entities.items()))
    renamed = registry.async_update_entity(
        old_entity_id, new_entity_id="sensor.my_own_index", name="My own index"
    )
    index_entities[renamed_unique_id] = renamed.entity_id

    async def set_generate_index(*, value: bool) -> None:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"],
            {"scan_interval": DEFAULT_SCAN_INTERVAL, "generate_index": value},
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()

    await set_generate_index(value=False)

    removed_line = (
        f"Radoff config entry {entry.entry_id} generates no index entities: "
        f"{len(index_entities)} removed"
    )
    assert (
        "custom_components.radoff",
        logging.INFO,
        removed_line,
    ) in caplog.record_tuples
    assert entry_entities(index=True) == {}
    assert entry_entities(index=False) == raw_entities
    assert all(hass.states.get(e) is None for e in index_entities.values())

    await set_generate_index(value=True)

    assert entry_entities(index=True) == index_entities
    restored = registry.async_get("sensor.my_own_index")
    assert restored is not None
    assert restored.name == "My own index"


async def test_a_field_the_schema_does_not_declare_becomes_a_raw_entity(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A telemetry field the schema does not declare becomes a bare, unitless entity."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["telemetry"]["radon_status"] = 2
    register_devices(requests_mock, payload)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.living_room_radon_status")
    assert state is not None
    assert state.state == "2"
    assert state.attributes.get("unit_of_measurement") is None
    assert state.attributes.get("device_class") is None
    assert hass.states.get("sensor.living_room_radon_status_index") is None


def _schema_slugs(fixture_name: str, *, with_index: bool) -> set[str]:
    """Entity slugs the given `measures-ranges` fixture implies."""
    schema = load_fixture(fixture_name)
    slugs = set(schema)
    if with_index:
        slugs |= {
            f"{name}_index" for name, measure in schema.items() if measure["ranges"]
        }
    return slugs


# One case per supported type; the others never reach the sensor platform.
@pytest.mark.parametrize(
    ("serial", "fixture_name"),
    [
        ("A1B2C3", "measures_ranges/nowplus.json"),
        ("D4E5F6", "measures_ranges/sense.json"),
    ],
)
async def test_entities_match_the_measures_the_type_declares(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    serial: str,
    fixture_name: str,
) -> None:
    """A device gets the entities its type declares, even with an empty telemetry block."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, load_fixture("devices_page.json"))

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    prefix = f"{DOMAIN}-{serial}-"
    built = {
        registry_entry.unique_id.removeprefix(prefix).removesuffix("-index")
        + ("_index" if registry_entry.unique_id.endswith("-index") else "")
        for registry_entry in registry.entities.values()
        if registry_entry.unique_id.startswith(prefix)
        and registry_entry.entity_category is None
        and registry_entry.unique_id.removeprefix(prefix) not in RADON_KEYS
    }

    assert built == _schema_slugs(fixture_name, with_index=True)


async def test_a_supported_type_the_catalogue_does_not_know_keeps_the_device(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A supported type the catalogue answers 404 for keeps its device and its telemetry."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(
        requests_mock,
        load_devices_fixture("devices_one_device.json"),
        with_schema=False,
    )
    requests_mock.get(
        f"{BASE_URL}/analytics/measures-ranges",
        status_code=404,
        json=load_fixture("errors/measures_ranges_unknown_type.json"),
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

    assert [device.serial_number for device in entry.runtime_data.data.devices] == [
        SERIAL
    ]
    assert entry.runtime_data.schemas["nowplus"] == {}

    state = hass.states.get("sensor.living_room_eco2")
    assert state is not None
    assert state.state == "600.0"
    assert state.attributes.get("unit_of_measurement") is None
    assert hass.states.get("sensor.living_room_eco2_index") is None


async def test_the_aqi_entities_are_created_enabled_with_a_state(
    setup_nominal_entry: MockConfigEntry,
    hass: HomeAssistant,
) -> None:
    """The AQI entity and its qualitative sibling are enabled and report a state."""
    registry = er.async_get(hass)

    for entity_id in (
        "sensor.living_room_air_quality",
        "sensor.living_room_air_quality_index",
    ):
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None, f"missing entity {entity_id}"
        assert registry_entry.disabled_by is None
        assert hass.states.get(entity_id) is not None


async def test_a_unit_outside_the_map_costs_the_unit_not_the_setup(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unmappable unit produces a WARNING and an entity without a unit."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    schema = load_fixture("measures_ranges/nowplus.json")
    schema["eco2"]["unit"] = "parsecs per fortnight"
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_measures_ranges(requests_mock, payloads={"nowplus": schema})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.living_room_co2")
    assert state is not None
    assert state.state == "600.0"
    assert state.attributes.get("unit_of_measurement") is None

    assert "parsecs per fortnight" in caplog.text
    assert any(
        record.levelname == "WARNING" and "parsecs per fortnight" in record.message
        for record in caplog.records
    )


async def _debug_lines_of_the_sensor_platform(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    *,
    page: dict[str, Any],
    payloads: dict[str, Any] | None,
) -> list[str]:
    """Set one entry up and return the DEBUG messages the sensor platform wrote."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, page)
    if payloads is not None:
        register_measures_ranges(requests_mock, payloads=payloads)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True},
        version=3,
    )
    entry.add_to_hass(hass)

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.sensor"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.radoff.sensor"
        and record.levelno == logging.DEBUG
    ]


async def test_the_line_on_a_type_without_a_schema_names_the_device_by_its_last_four(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on a device whose type has no schema carries the serial's last four characters only."""
    lines = await _debug_lines_of_the_sensor_platform(
        hass,
        caplog,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        page=load_devices_fixture("devices_one_device.json"),
        payloads={},
    )

    (line,) = [line for line in lines if "No measurement schema" in line]
    assert "...0001" in line
    assert SERIAL not in line


async def test_the_line_on_an_undeclared_telemetry_field_names_the_device_by_its_last_four(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on a telemetry field the schema does not declare carries the serial's last four characters only."""
    page = load_devices_fixture("devices_one_device.json")
    page["devices"][0]["telemetry"]["canary_field"] = 1.5

    lines = await _debug_lines_of_the_sensor_platform(
        hass,
        caplog,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        page=page,
        payloads=None,
    )

    (line,) = [line for line in lines if "canary_field" in line]
    assert "...0001" in line
    assert SERIAL not in line


# --------------------------------------------------------------------------
# Availability comes from `connection_status`
# --------------------------------------------------------------------------
#
# One helper for this group instead of the inline boilerplate the tests
# above repeat: every case below is "set the entry up against a payload
# with one field changed", and six copies of the same fifteen lines would
# bury the one line that differs.


async def _setup_with(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    payload: dict[str, Any],
) -> MockConfigEntry:
    """Set one entry up against `payload` as the device list."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, payload)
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


@pytest.mark.parametrize(
    ("connection_status", "expected_available"),
    [
        ("connected", True),
        # Not connected, with a full and fresh telemetry block - the
        # fixture's - and unavailable all the same. Availability is the
        # connection, not the data.
        ("disconnected", False),
        # A value from outside the enumeration we have. Available, because
        # "not connected" is a claim we can only make about a value we
        # recognise.
        ("evaporated", True),
        # Same string as the first case, spelled differently. Matched, not
        # treated as new: see `classify_connection_status`.
        ("CONNECTED", True),
        # No field at all: nothing is known, so nothing is asserted.
        (None, True),
    ],
)
async def test_availability_follows_connection_status(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    connection_status: str | None,
    expected_available: bool,
) -> None:
    """An entity is unavailable when its device says `disconnected`, and at no other time."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["connection_status"] = connection_status

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    state = hass.states.get("sensor.living_room_temperature")
    assert state is not None
    assert (state.state != "unavailable") is expected_available
    if expected_available:
        # Available *and* showing the value, not merely not-unavailable.
        assert state.state == "20.9"


async def test_an_unknown_connection_status_warns_once(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unseen `connection_status` warns once per value, not once per device."""
    payload = load_devices_fixture("devices_two_devices.json")
    for device in payload["devices"]:
        device["connection_status"] = "evaporated"

    caplog.clear()
    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "evaporated" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "KNOWN_CONNECTION_STATUSES" in warnings[0].getMessage()

    for entity_id in (
        "sensor.living_room_temperature",
        "sensor.bedroom_temperature",
    ):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state != "unavailable"


async def test_the_diagnostic_attributes_carry_both_timestamps(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The entity carries the measurement time, the status time and both status fields."""
    payload = load_devices_fixture("devices_one_device.json")
    telemetry_timestamp = payload["devices"][0]["telemetry"]["timestamp"]
    connection_timestamp = payload["devices"][0]["connection_status_updated_at"]

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    state = hass.states.get("sensor.living_room_temperature")
    assert state is not None
    assert state.attributes["last_measured_at"] == telemetry_timestamp
    assert state.attributes["connection_status_updated_at"] == connection_timestamp
    assert state.attributes["connection_status"] == "connected"
    assert state.attributes["status"] == "active"


async def test_a_restart_restores_the_last_known_value(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A restart restores the last known value together with the timestamp it arrived with."""
    restored_measured_at = "2026-09-07T08:15:00+00:00"
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(
                    "sensor.living_room_temperature",
                    "19.5",
                    attributes={"last_measured_at": restored_measured_at},
                ),
                {"native_value": 19.5, "native_unit_of_measurement": "°C"},
            ),
        ),
    )

    payload = load_devices_fixture("devices_no_telemetry.json")
    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    state = hass.states.get("sensor.living_room_temperature")
    assert state is not None
    assert state.state == "19.5"
    assert state.attributes["last_measured_at"] == restored_measured_at


async def test_a_connected_device_with_no_status_timestamp_is_available(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A missing `connection_status_updated_at` drops the attribute and nothing else."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"][0]["connection_status_updated_at"] = None

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    state = hass.states.get("sensor.living_room_temperature")
    assert state is not None
    assert state.state == "20.9"
    assert "connection_status_updated_at" not in state.attributes


def test_the_staleness_multiplier_is_gone_from_the_codebase() -> None:
    """No `DEFAULT_STALE_MULTIPLIER` survives in the integration, comments included."""
    integration = Path("custom_components/radoff")
    offenders = [
        path.name
        for path in sorted(integration.rglob("*.py"))
        if "DEFAULT_STALE_MULTIPLIER" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


SENSE_FIXTURE = "devices_sense.json"


def _sense_entity_ids(hass: HomeAssistant) -> dict[str, str]:
    """`{slug: entity_id}` of the Sense's measure entities, read from the registry."""
    serial = load_fixture(SENSE_FIXTURE)["devices"][0]["serial_number"]
    prefix = f"{DOMAIN}-{serial}-"
    return {
        registry_entry.unique_id.removeprefix(prefix).replace("-index", "_index"): (
            registry_entry.entity_id
        )
        for registry_entry in er.async_get(hass).entities.values()
        if registry_entry.unique_id.startswith(prefix)
        and registry_entry.entity_category is None
        and registry_entry.unique_id.removeprefix(prefix) not in RADON_KEYS
    }


async def test_a_sense_shows_every_reading_it_sends(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense gets exactly its schema's entities, each showing its telemetry value."""
    payload = load_devices_fixture(SENSE_FIXTURE)
    telemetry = payload["devices"][0]["telemetry"]

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    entity_ids = _sense_entity_ids(hass)
    schema = load_fixture("measures_ranges/sense.json")
    # Equality, not inclusion: a telemetry field the schema does not declare
    # would add a raw entity here, and it is logged at DEBUG only.
    assert set(entity_ids) == _schema_slugs(
        "measures_ranges/sense.json", with_index=True
    )
    for slug in schema:
        state = hass.states.get(entity_ids[slug])
        assert state is not None, f"missing state for {slug}"
        assert state.state == str(float(telemetry[slug])), slug


async def test_radon_has_the_radon_device_class(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The radon entity is a Bq/m³ measurement with the radon device class."""
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    radon = hass.states.get(_sense_entity_ids(hass)["radon_bqm3"])
    assert radon is not None
    assert radon.attributes.get("device_class") == "radon"
    assert radon.attributes.get("unit_of_measurement") == "Bq/m³"
    assert radon.attributes.get("state_class") == "measurement"


async def test_a_sense_radon_reading_is_in_becquerel_with_its_band(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The radon entity reads in Bq/m³; its index picks the band the value falls in."""
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    entity_ids = _sense_entity_ids(hass)
    radon = hass.states.get(entity_ids["radon_bqm3"])
    assert radon is not None
    assert radon.state == "250.0"
    assert radon.attributes.get("unit_of_measurement") == "Bq/m³"

    index = hass.states.get(entity_ids["radon_bqm3_index"])
    assert index is not None
    # 200 < 250 <= 300: the third band, which the API calls "good".
    assert index.state == "good"
    assert index.attributes.get("device_class") == "enum"


@pytest.mark.parametrize(
    ("slug", "precision"),
    [
        ("radon_bqm3", 0),
        ("internal_temperature", 1),
        # Home Assistant infers no precision of its own for these: they are
        # in no `UNITS_PRECISION` entry, so only the integration's own value
        # can put one in the registry.
        ("tvoc", 0),
        ("eco2", 0),
        ("pm25", 1),
        ("relative_humidity", 0),
    ],
)
async def test_value_sensors_suggest_display_precision(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    slug: str,
    precision: int,
) -> None:
    """The registry keeps the suggested display precision of each value sensor."""
    payload = load_devices_fixture(SENSE_FIXTURE)
    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    entry = er.async_get(hass).async_get(_sense_entity_ids(hass)[slug])

    assert entry is not None
    assert entry.options["sensor"]["suggested_display_precision"] == precision


async def test_index_sensors_have_no_precision(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """No `*_index` entity carries a suggested display precision."""
    payload = load_devices_fixture(SENSE_FIXTURE)
    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)
    registry = er.async_get(hass)
    index_ids = [
        entity_id
        for slug, entity_id in _sense_entity_ids(hass).items()
        if slug.endswith("_index")
    ]
    assert index_ids

    for entity_id in index_ids:
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert "suggested_display_precision" not in entry.options.get("sensor", {})


async def test_radon_stays_in_becquerel_on_a_us_customary_install(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A new radon entity reads in Bq/m³ even where Home Assistant defaults to pCi/L."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    radon = hass.states.get(_sense_entity_ids(hass)["radon_bqm3"])
    assert radon is not None
    assert radon.attributes.get("unit_of_measurement") == "Bq/m³"


async def test_radon_crossed_threshold_trigger_fires_on_sense(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An `air_quality.radon_crossed_threshold` automation fires when a Sense's radon crosses it."""
    payload = load_devices_fixture(SENSE_FIXTURE)
    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)
    radon_id = _sense_entity_ids(hass)["radon_bqm3"]
    calls = async_mock_service(hass, "test", "automation")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "trigger": {
                    "trigger": "air_quality.radon_crossed_threshold",
                    "target": {"entity_id": radon_id},
                    "options": {
                        "threshold": {
                            "type": "above",
                            "value": {
                                "number": 300,
                                "unit_of_measurement": "Bq/m³",
                            },
                        },
                    },
                },
                "action": {"action": "test.automation"},
            }
        },
    )
    await hass.async_block_till_done()
    assert not calls

    payload["devices"][0]["telemetry"]["radon_bqm3"] = 350.0
    register_devices(requests_mock, payload)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("language", "radon_name", "index_name"),
    [
        ("en", "Bedroom Radon", "Bedroom Radon Index"),
        ("it", "Bedroom Radon", "Bedroom Radon Indice"),
    ],
)
async def test_a_sense_radon_entity_is_named_in_the_user_language(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    language: str,
    radon_name: str,
    index_name: str,
) -> None:
    """The radon entity and its index take their names from the configured language."""
    hass.config.language = language
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    entity_ids = _sense_entity_ids(hass)
    radon = hass.states.get(entity_ids["radon_bqm3"])
    index = hass.states.get(entity_ids["radon_bqm3_index"])
    assert radon is not None
    assert index is not None
    assert radon.attributes.get("friendly_name") == radon_name
    assert index.attributes.get("friendly_name") == index_name


async def test_a_sense_sets_up_without_warnings(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Setting up a Sense logs nothing at WARNING or above from the integration."""
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
        and record.levelno >= logging.WARNING
    ] == []


async def test_a_reading_beats_the_value_restored_from_before(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A value restored from before the setup gives way to the first poll's reading."""
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(
                    "sensor.bedroom_radon",
                    "140.6",
                    attributes={"last_measured_at": "2026-02-02T08:00:00+00:00"},
                ),
                {"native_value": 140.6, "native_unit_of_measurement": "Bq/m³"},
            ),
        ),
    )
    payload = load_devices_fixture(SENSE_FIXTURE)

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    radon = hass.states.get("sensor.bedroom_radon")
    assert radon is not None
    assert radon.state == "250.0"
    assert radon.attributes["last_measured_at"] != "2026-02-02T08:00:00+00:00"


async def test_a_disconnected_sense_is_unavailable(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Every enabled entity of a Sense is unavailable while it reports `disconnected`."""
    payload = load_devices_fixture(SENSE_FIXTURE)
    payload["devices"][0]["connection_status"] = "disconnected"

    await _setup_with(hass, monkeypatch, requests_mock, config_entry_v3_data, payload)

    states = [
        hass.states.get(entity_id) for entity_id in _sense_entity_ids(hass).values()
    ]
    enabled = [state for state in states if state is not None]
    assert enabled
    assert {state.state for state in enabled} == {"unavailable"}
