"""
Config entry migration to the current version, and the guards that run after it.

Covers: the data migration, the re-keying of a released installation and the
lack of one on a raelix 2.0.x installation, the missing-domain repair, schema
fetching, unsupported registered devices.
"""

from __future__ import annotations

import ast
import logging
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_CLIENT_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

import custom_components.radoff
from custom_components.radoff import async_migrate_entry
from custom_components.radoff.api import (
    AuthChallengeRequiredError,
    AuthExpiredError,
    AuthInvalidError,
)
from custom_components.radoff.const import (
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONF_POOL_ID,
    CONF_POOL_REGION,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ISSUE_MISSING_DOMAIN_PREFIX,
    ISSUE_UNSUPPORTED_DEVICES,
)
from custom_components.radoff.coordinator import RadoffCoordinator

from .conftest import (
    REGISTRY_RAELIX_2_0_1,
    auth_result,
    load_devices_fixture,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_measures_ranges,
    seed_released_registry,
)

DOMAIN_ID = "aaaaaaaa-0000-0000-0000-000000000001"
DOMAIN_PREFIX = "home1234"

# The two devices of the released-installation fixture, as their serial
# numbers - which is what every migrated identifier is built from.
SERIAL_NOWPLUS = "AA11BB"
SERIAL_NOW = "CC22DD"
DEVICE_UUID = "11111111-1111-4111-8111-111111111111"

# The Now+ of the raelix 2.0.1 fixture.
SERIAL_RAELIX = "EE33FF"


def _issue_id(entry: MockConfigEntry) -> str:
    return f"{ISSUE_MISSING_DOMAIN_PREFIX}_{entry.entry_id}"


def _legacy(slug: str, device_uuid: str = DEVICE_UUID) -> str:
    """The unique_id the released version gave one reading of one device."""
    return f"{DOMAIN}-{device_uuid}-{slug}"


def _register_device(hass: HomeAssistant, entry: MockConfigEntry, serial: str) -> str:
    """Register one Radoff device the way the integration itself does."""
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, serial)},
            name=f"Radoff {serial}",
            manufacturer="Radoff",
        )
        .id
    )


# ---------------------------------------------------------------------------
# The entry's own `data`
# ---------------------------------------------------------------------------


async def test_migrate_v1_strips_cognito_fields_and_moves_index(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """Migrating VERSION 1 drops the Cognito fields and moves `generate_index` to options."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    assert CONF_CLIENT_ID not in entry.data
    assert CONF_POOL_ID not in entry.data
    assert CONF_POOL_REGION not in entry.data
    assert CONF_INDEX not in entry.data
    assert CONF_DOMAIN_PREFIX not in entry.data
    assert entry.data["username"] == "user@example.com"
    assert entry.options[CONF_INDEX] is False


async def test_migrate_v1_defaults_index_when_absent(
    hass: HomeAssistant,
) -> None:
    """`generate_index` defaults to True in options when never set in data (v1)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={"username": "user@example.com", "password": "hunter2"},
        options={},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.options[CONF_INDEX] is True


async def test_migrate_v2_drops_the_arch_1x_domain_id(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v2_data: dict[str, Any],
) -> None:
    """An arch 1.x `domain_id` UUID is dropped, not carried over or translated."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, minor_version=2, data=config_entry_v2_data
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    assert "domain_id" not in entry.data
    assert CONF_DOMAIN_PREFIX not in entry.data
    assert entry.data["username"] == "user@example.com"
    assert DOMAIN_ID in caplog.text


async def test_migrate_keeps_a_domain_prefix_already_present(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """A `domain_prefix` already in `data` is carried over untouched."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=config_entry_v3_data)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert entry.data[CONF_DOMAIN_PREFIX] == DOMAIN_PREFIX


# ---------------------------------------------------------------------------
# The entity registry of a real released installation
# ---------------------------------------------------------------------------

# What the 32 identifiers of the released backup become. Written out rather
# than computed from the map the code uses, deliberately: a test that builds
# its expectation with the implementation's own table asserts that the table
# is self-consistent, not that it is right.
EXPECTED_MIGRATION = {
    "airqualityindex": "aqi_value",
    "eco2": "eco2",
    "eco2-index": "eco2-index",
    "internal_temperature": "internal_temperature",
    "internal_temperature-index": "internal_temperature-index",
    "pm1": "pm1",
    "pm1-index": "pm1-index",
    "pm10": "pm10",
    "pm10-index": "pm10-index",
    "pm25": "pm25",
    "pm25-index": "pm25-index",
    "pressure": "pressure",
    "relative_humidity": "relative_humidity",
    "relative_humidity-index": "relative_humidity-index",
    "tvoc": "tvoc",
    "tvoc-index": "tvoc-index",
}


def _expected_unique_ids() -> set[str]:
    """The 32 identifiers a migrated released installation must hold."""
    return {
        f"{DOMAIN}-{serial}-{new}"
        for serial in (SERIAL_NOWPLUS, SERIAL_NOW)
        for new in EXPECTED_MIGRATION.values()
    }


async def test_a_released_backup_keeps_every_entity_id_and_gains_serial_keys(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """A released backup keeps every `entity_id` and gains serial-keyed identifiers."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    before = seed_released_registry(hass, entry)
    assert len(before) == 32

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    after = er.async_entries_for_config_entry(registry, entry.entry_id)

    assert len(after) == 32
    assert {entity.unique_id for entity in after} == _expected_unique_ids()

    # The entity_id of every one of them is exactly where it was, which is
    # what `states` and the hourly `statistics` series are attached to.
    assert {entity.entity_id for entity in after} == set(before.values())


async def test_the_released_backup_migration_is_idempotent(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """Running the migration twice changes nothing the second time."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    seed_released_registry(hass, entry)

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    first_pass = {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    # Not the version guard doing the work: the entry is put back to a
    # pre-migration version so the whole pass runs again over entities that
    # have already been re-keyed.
    hass.config_entries.async_update_entry(entry, version=1, minor_version=1)

    assert await async_migrate_entry(hass, entry)

    second_pass = {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert second_pass == first_pass


async def test_a_raelix_2_0_1_installation_keeps_every_entity_as_it_is(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """A raelix 2.0.1 installation reaches the current version with its registry unchanged."""
    # 2.0.1's config flow stores exactly the VERSION 1 fields, so its entry
    # also takes the missing-domain repair tested further down.
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    before = seed_released_registry(hass, entry, registry_fixture=REGISTRY_RAELIX_2_0_1)
    assert len(before) == 18

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    after = {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    # Measures already keyed on the serial, and the two diagnostic entities
    # under the identifiers this integration also gives them.
    assert after == before
    assert entry.version == CONFIG_ENTRY_VERSION


async def test_an_entity_raelix_2_0_0_re_created_leaves_its_predecessor_alone(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v1_data: dict[str, Any],
) -> None:
    """The entity 2.0.0 left behind keeps its original `entity_id` and identifier."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    # 1.0.0 registered the predecessor first, so it holds the original
    # entity_id and 2.0.0's successor got the `_2` one.
    registry = er.async_get(hass)
    predecessor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("eco2"),
        suggested_object_id="soggiorno_anidride_carbonica",
        config_entry=entry,
        device_id=_register_device(hass, entry, SERIAL_RAELIX),
    )
    created = seed_released_registry(
        hass, entry, registry_fixture=REGISTRY_RAELIX_2_0_1
    )
    successor = f"{DOMAIN}-{SERIAL_RAELIX}-eco2"
    assert created[successor] == "sensor.soggiorno_anidride_carbonica_2"

    assert await async_migrate_entry(hass, entry)

    kept = registry.async_get("sensor.soggiorno_anidride_carbonica")
    assert kept is not None
    assert kept.id == predecessor.id
    assert kept.unique_id == _legacy("eco2")
    assert registry.async_get(created[successor]).unique_id == successor
    assert "already held by" in caplog.text


async def test_an_occupied_target_unique_id_is_not_overwritten(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v1_data: dict[str, Any],
) -> None:
    """A target `unique_id` another entity already holds is left alone."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain=DOMAIN, version=3, data=config_entry_v1_data)
    other.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    legacy = registry.async_get_or_create(
        "sensor", DOMAIN, _legacy("eco2"), config_entry=entry, device_id=device_id
    )
    occupant = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}-{SERIAL_NOWPLUS}-eco2", config_entry=other
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_get(legacy.entity_id).unique_id == _legacy("eco2")
    assert (
        registry.async_get(occupant.entity_id).unique_id
        == f"{DOMAIN}-{SERIAL_NOWPLUS}-eco2"
    )
    assert "already held by" in caplog.text
    # The entry still reaches the current version: the re-keying it could do is done,
    # and an entry left behind would run the whole migration again on every
    # restart for a conflict that is not going to resolve itself.
    assert entry.version == CONFIG_ENTRY_VERSION


async def test_an_orphaned_average_entity_is_removed_not_left_unavailable(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v1_data: dict[str, Any],
) -> None:
    """The `*_average` entity that loses the race for `aqi_value` is removed, not orphaned."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    pre_existing = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("airqualityindex"),
        config_entry=entry,
        device_id=device_id,
        suggested_object_id="living_room_air_quality",
    )
    newcomer = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("airqualityindex_average"),
        config_entry=entry,
        device_id=device_id,
        suggested_object_id="living_room_air_quality_average",
    )

    assert await async_migrate_entry(hass, entry)

    migrated = registry.async_get(pre_existing.entity_id)
    assert migrated is not None
    assert migrated.unique_id == f"{DOMAIN}-{SERIAL_NOWPLUS}-aqi_value"
    assert registry.async_get(newcomer.entity_id) is None
    assert "can never receive a value again" in caplog.text


async def test_a_lone_average_entity_is_migrated_not_removed(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """A lone `airqualityindex_average` is re-keyed onto `aqi_value`, keeping its history."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    aqi = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("airqualityindex_average"),
        config_entry=entry,
        device_id=device_id,
        suggested_object_id="living_room_air_quality",
    )

    assert await async_migrate_entry(hass, entry)

    migrated = registry.async_get(aqi.entity_id)
    assert migrated is not None
    assert migrated.unique_id == f"{DOMAIN}-{SERIAL_NOWPLUS}-aqi_value"
    # States and statistics hang off the `entity_id`, not off the unique id:
    # the row found under the new key has to be the row that was already there.
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}-{SERIAL_NOWPLUS}-aqi_value"
        )
        == aqi.entity_id
    )


async def test_an_entity_without_a_device_is_left_intact(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v1_data: dict[str, Any],
) -> None:
    """An entity with no device has no serial to be re-keyed onto, and is left intact."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    registry = er.async_get(hass)
    orphan = registry.async_get_or_create(
        "sensor", DOMAIN, _legacy("pressure"), config_entry=entry
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_get(orphan.entity_id).unique_id == _legacy("pressure")
    assert "no device to read a serial number from" in caplog.text


async def _reload_after_migrating(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
    entry: MockConfigEntry,
) -> list[logging.LogRecord]:
    """Migrate by setting the entry up, reload it, and return what the reload wrote."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_fixture("devices_empty.json"))
    caplog.set_level(logging.DEBUG)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == CONFIG_ENTRY_VERSION

    caplog.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
    ]


def _assert_only_the_counted_summary(
    records: list[logging.LogRecord], *, counts: str, held_back: list[str]
) -> None:
    """Assert a setup wrote the summary with `counts` and none of `held_back`, at any level."""
    for record in records:
        for value in held_back:
            assert value not in record.getMessage(), record.getMessage()
    summaries = [
        record.getMessage()
        for record in records
        if "entity migration of config entry" in record.getMessage()
    ]
    assert len(summaries) == 1
    assert counts in summaries[0]


async def test_a_setup_after_a_kept_entity_writes_only_the_counted_summary(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A reload after a kept entity writes the counts of the run and no entity_id, unique_id or serial."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, minor_version=2, data=config_entry_v3_data
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    predecessor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("eco2"),
        suggested_object_id="soggiorno_anidride_carbonica",
        config_entry=entry,
        device_id=device_id,
    )
    successor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}-{SERIAL_NOWPLUS}-eco2",
        suggested_object_id="soggiorno_anidride_carbonica_2",
        config_entry=entry,
        device_id=device_id,
    )

    records = await _reload_after_migrating(
        hass, monkeypatch, requests_mock, caplog, entry
    )

    _assert_only_the_counted_summary(
        records,
        counts="0 migrated, 0 removed as duplicates, 1 left alone "
        "(0 with no device to read a serial from, 1 whose new identifier "
        "belongs to another entity)",
        held_back=[
            predecessor.entity_id,
            successor.entity_id,
            predecessor.unique_id,
            successor.unique_id,
            SERIAL_NOWPLUS,
        ],
    )


async def test_a_setup_after_an_entity_with_no_device_writes_only_the_counted_summary(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A reload after an entity with no device writes the counts of the run and no entity_id or unique_id."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, minor_version=2, data=config_entry_v3_data
    )
    entry.add_to_hass(hass)
    orphan = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("pressure"),
        suggested_object_id="soggiorno_pressione",
        config_entry=entry,
    )

    records = await _reload_after_migrating(
        hass, monkeypatch, requests_mock, caplog, entry
    )

    _assert_only_the_counted_summary(
        records,
        counts="0 migrated, 0 removed as duplicates, 1 left alone "
        "(1 with no device to read a serial from, 0 whose new identifier "
        "belongs to another entity)",
        held_back=[orphan.entity_id, orphan.unique_id],
    )


async def test_a_setup_that_migrates_and_removes_entities_names_none_of_them(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A setup that re-keys, removes and clears a unit override writes the counts and none of the identifiers."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_fixture("devices_empty.json"))
    caplog.set_level(logging.DEBUG)

    # At version 3 the migration of the entry no longer re-keys, so the setup
    # is the only caller.
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=config_entry_v3_data)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    legacy = {
        slug: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            _legacy(slug),
            suggested_object_id=f"soggiorno_{slug}",
            config_entry=entry,
            device_id=device_id,
        )
        for slug in ("eco2", "tvoc", "airqualityindex", "airqualityindex_average")
    }
    registry.async_update_entity_options(
        legacy["tvoc"].entity_id, "sensor", {"unit_of_measurement": "ppb"}
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(legacy["airqualityindex_average"].entity_id) is None
    assert not registry.async_get(legacy["tvoc"].entity_id).options.get("sensor")
    records = [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
    ]
    _assert_only_the_counted_summary(
        records,
        counts="3 migrated, 1 removed as duplicates, 0 left alone",
        held_back=[
            SERIAL_NOWPLUS,
            *(entity.entity_id for entity in legacy.values()),
            *(entity.unique_id for entity in legacy.values()),
        ],
    )


async def test_an_identifier_this_migration_does_not_know_is_left_alone(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """An identifier this migration does not recognise is left alone."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    untouched = [
        f"{DOMAIN}-{SERIAL_NOWPLUS}-aqi_value",
        f"{DOMAIN}-{SERIAL_NOWPLUS}-radon_bqm3-index",
        "someone-elses-identifier",
    ]
    created = {
        unique_id: registry.async_get_or_create(
            "sensor", DOMAIN, unique_id, config_entry=entry, device_id=device_id
        )
        for unique_id in untouched
    }

    assert await async_migrate_entry(hass, entry)

    for unique_id, entity in created.items():
        assert registry.async_get(entity.entity_id).unique_id == unique_id


async def test_another_entrys_entities_are_not_migrated_by_this_ones_pass(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """Another entry's entities are left to that entry's own migration pass."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    other.add_to_hass(hass)

    device_id = _register_device(hass, other, SERIAL_NOW)
    registry = er.async_get(hass)
    foreign = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        _legacy("tvoc", "22222222-2222-4222-8222-222222222222"),
        config_entry=other,
        device_id=device_id,
    )

    assert await async_migrate_entry(hass, entry)

    assert registry.async_get(foreign.entity_id).unique_id == _legacy(
        "tvoc", "22222222-2222-4222-8222-222222222222"
    )


async def test_the_tvoc_display_unit_override_is_cleared(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """A display-unit override on tvoc is cleared, because tvoc no longer has that unit."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)
    created = seed_released_registry(
        hass,
        entry,
        slugs={SERIAL_NOWPLUS: ["tvoc", "eco2"]},
        unit_overrides={"tvoc": "mg/m³", "eco2": "ppm"},
    )

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    tvoc = registry.async_get(created[_legacy("tvoc")])
    assert tvoc.unique_id == f"{DOMAIN}-{SERIAL_NOWPLUS}-tvoc"
    assert tvoc.options.get("sensor", {}).get("unit_of_measurement") is None

    # And only tvoc: eco2 is still ppm before and after, so its override is
    # a setting the user made and this migration has no business touching.
    eco2 = registry.async_get(created[_legacy("eco2")])
    assert eco2.options["sensor"]["unit_of_measurement"] == "ppm"


# ---------------------------------------------------------------------------
# The setup guard and its repair
# ---------------------------------------------------------------------------


async def test_upgrade_of_a_real_v1_entry_raises_a_repair_not_a_keyerror(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    config_entry_v1_data: dict[str, Any],
) -> None:
    """A real v1 entry upgrading stops with a translated `ConfigEntryError` and a repair."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == CONFIG_ENTRY_VERSION
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == ISSUE_MISSING_DOMAIN_PREFIX
    assert "KeyError" not in caplog.text

    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry))
    assert issue is not None
    assert issue.is_fixable
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.data == {"entry_id": entry.entry_id}
    # Every Radoff entry is titled "Radoff": with two accounts configured,
    # the username is the only thing that tells the two repair cards apart.
    assert issue.translation_placeholders == {"username": "user@example.com"}


async def test_a_qa_entry_on_the_old_domain_id_also_gets_the_repair(
    hass: HomeAssistant, config_entry_v2_data: dict[str, Any]
) -> None:
    """An entry carrying an arch 1.x `domain_id` reaches the same repair."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, minor_version=2, data=config_entry_v2_data
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == ISSUE_MISSING_DOMAIN_PREFIX
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is not None


async def test_setup_with_a_domain_prefix_clears_a_stale_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An entry that does have its `domain_prefix` loads and drops any leftover issue."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_fixture("devices_empty.json"))

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        minor_version=1,
        data=config_entry_v3_data,
        options={CONF_INDEX: True},
    )
    entry.add_to_hass(hass)

    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_MISSING_DOMAIN_PREFIX,
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None


# ---------------------------------------------------------------------------
# The schema call at setup
# ---------------------------------------------------------------------------


async def test_the_schema_is_fetched_once_per_type_and_cached(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The schema is fetched once per device type and cached, not once per device."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_fixture("devices_two_devices.json"))

    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    schema_calls = [
        request
        for request in requests_mock.request_history
        if request.path == "/analytics/measures-ranges"
    ]
    types_asked = [request.qs["device_type"][0] for request in schema_calls]

    assert types_asked == ["nowplus"]
    assert set(types_asked) == set(entry.runtime_data.schemas)
    # And the cache holds real measures, not empty placeholders.
    assert all(entry.runtime_data.schemas.values())


async def test_a_schema_endpoint_that_is_down_retries_instead_of_loading(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A schema endpoint that is down raises `ConfigEntryNotReady`, and is retried."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_measures_ranges(requests_mock, payloads={}, status_code=500)

    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_429_on_the_schema_call_names_itself_and_retries(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 429 on the schema call retries the setup, and the log names the rate limit."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_measures_ranges(
        requests_mock, payloads={}, status_code=HTTPStatus.TOO_MANY_REQUESTS
    )

    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "rate limit reached while fetching the measurement schema" in caplog.text


async def test_a_schema_that_fails_to_load_says_so_in_a_translated_error(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A schema failure at setup retries with the translated key and the scrubbed text."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_measures_ranges(requests_mock, payloads={}, status_code=500)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_domain == DOMAIN
    assert entry.error_reason_translation_key == "schema_unavailable"
    assert set(entry.error_reason_translation_placeholders) == {"error"}
    assert entry.reason.startswith("The Radoff measurement schema could not be loaded")


async def test_a_rate_limited_schema_says_so_in_a_translated_error(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 429 on the schema call at setup retries with its own translated key."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    register_measures_ranges(
        requests_mock, payloads={}, status_code=HTTPStatus.TOO_MANY_REQUESTS
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_domain == DOMAIN
    assert entry.error_reason_translation_key == "schema_rate_limited"
    assert set(entry.error_reason_translation_placeholders) == {"error"}
    assert entry.reason.startswith("Radoff asked to slow down")


@pytest.mark.parametrize(
    ("raised", "key"),
    [
        (AuthInvalidError(f"bad {DOMAIN_PREFIX}"), "auth_invalid"),
        (AuthExpiredError(f"expired {DOMAIN_PREFIX}"), "auth_invalid"),
        (AuthChallengeRequiredError("SMS_MFA"), "auth_challenge_required"),
    ],
    ids=["invalid", "expired", "challenge"],
)
async def test_credentials_lost_during_setup_start_a_translated_reauth(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    raised: Exception,
    key: str,
) -> None:
    """Credentials that stop working during setup raise the translated auth failure, scrubbed."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))

    async def _fail(self: Any, devices: Any = None) -> None:  # noqa: ARG001
        raise raised

    monkeypatch.setattr(RadoffCoordinator, "async_load_schemas", _fail)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_domain == DOMAIN
    assert entry.error_reason_translation_key == key
    error = entry.error_reason_translation_placeholders["error"]
    assert DOMAIN_PREFIX not in error


# ---------------------------------------------------------------------------
# Devices of a type no longer supported, already registered
# ---------------------------------------------------------------------------

# The `now` of the released installation is also in the mixed poll, as a `now`.
MIXED_POLL = "devices_unsupported_type.json"
SERIAL_ACTIVE_NOWPLUS = "A1B2C3"


def _unsupported_issue(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_UNSUPPORTED_DEVICES}_{entry.entry_id}"
    )


def _device_id(hass: HomeAssistant, entry: MockConfigEntry, serial: str) -> str:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, serial), entry.entry_id
    )
    assert device is not None
    return device.id


async def _setup_released_installation(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    poll: dict[str, Any],
) -> MockConfigEntry:
    """Set up a released installation's registry against one device-list poll."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, poll)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    seed_released_registry(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _remove_from_the_interface(
    hass: HomeAssistant, hass_ws_client: Any, device_id: str
) -> dict[str, Any]:
    """Ask for a device's removal the way the device page does."""
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device_id}
    )
    response = await client.receive_json()
    await hass.async_block_till_done()
    return response


async def test_a_registered_device_of_a_left_out_type_is_kept_with_a_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A registered `now` keeps its device and entities, and one repair names it."""
    entry = await _setup_released_installation(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture(MIXED_POLL),
    )

    device_id = _device_id(hass, entry, SERIAL_NOW)
    entities = er.async_entries_for_device(
        er.async_get(hass), device_id, include_disabled_entities=True
    )
    assert len(entities) == 16
    issue = _unsupported_issue(hass, entry)
    assert issue is not None
    assert issue.is_fixable is False
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.config_entry_id == entry.entry_id
    assert issue.translation_placeholders["devices"] == "Test Now"


async def test_an_entry_with_no_registered_left_out_device_has_no_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Left-out devices that were never registered raise no repair."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture(MIXED_POLL))
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _unsupported_issue(hass, entry) is None


async def test_removing_the_last_left_out_device_clears_the_repair(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The device page removes a left-out device with its entities, and the repair goes with it."""
    entry = await _setup_released_installation(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture(MIXED_POLL),
    )
    device_id = _device_id(hass, entry, SERIAL_NOW)
    assert _unsupported_issue(hass, entry) is not None

    response = await _remove_from_the_interface(hass, hass_ws_client, device_id)

    assert response["success"]
    assert dr.async_get(hass).async_get(device_id) is None
    assert (
        er.async_entries_for_device(
            er.async_get(hass), device_id, include_disabled_entities=True
        )
        == []
    )
    assert _unsupported_issue(hass, entry) is None


async def test_a_device_still_polled_as_supported_cannot_be_removed(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The device page refuses to remove a `nowplus` the last poll still delivered."""
    entry = await _setup_released_installation(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture(MIXED_POLL),
    )
    device_id = _device_id(hass, entry, SERIAL_ACTIVE_NOWPLUS)

    response = await _remove_from_the_interface(hass, hass_ws_client, device_id)

    assert not response["success"]
    assert dr.async_get(hass).async_get(device_id) is not None


async def test_a_device_can_be_removed_while_the_entry_is_not_loaded(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """With the entry retrying its setup, the device page still removes a device."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, {"message": "boom"}, status_code=500)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=config_entry_v3_data, options={CONF_INDEX: True}
    )
    entry.add_to_hass(hass)
    seed_released_registry(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    device_id = _device_id(hass, entry, SERIAL_NOW)

    response = await _remove_from_the_interface(hass, hass_ws_client, device_id)

    assert response["success"]
    assert dr.async_get(hass).async_get(device_id) is None


async def test_a_device_that_changes_type_moves_the_repair_without_a_reload(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A registered `nowplus` turning `now` joins the repair, and a `now` turning `nowplus` leaves it."""
    entry = await _setup_released_installation(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture(MIXED_POLL),
    )

    poll = load_devices_fixture(MIXED_POLL)
    for device in poll["devices"]:
        if device["serial_number"] == SERIAL_ACTIVE_NOWPLUS:
            device["type"] = "now"
        elif device["serial_number"] == SERIAL_NOW:
            device["type"] = "nowplus"
    register_devices(requests_mock, poll)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    issue = _unsupported_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders["devices"] == "Living Room"


async def test_removing_the_entry_removes_its_repair(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The repair belongs to its entry and goes when the entry does."""
    entry = await _setup_released_installation(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        load_devices_fixture(MIXED_POLL),
    )
    assert _unsupported_issue(hass, entry) is not None

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _unsupported_issue(hass, entry) is None


# ---------------------------------------------------------------------------
# The arch 1.x domain names, which no code may use
# ---------------------------------------------------------------------------


def test_the_arch_1x_domain_names_are_gone_from_the_code() -> None:
    """No code *uses* the arch 1.x domain names; an AST walk, so comments may keep them."""
    forbidden = {
        "CONF_DOMAIN_ID",
        "ISSUE_MISSING_DOMAIN_ID",
        "_extract_domain_claims",
    }
    integration_dir = Path(custom_components.radoff.__file__).parent

    offenders: list[str] = []
    for path in sorted(integration_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            used = None
            if isinstance(node, ast.Name):
                used = node.id
            elif isinstance(node, ast.Attribute):
                used = node.attr
            elif isinstance(node, ast.alias):
                used = node.name
            if used in forbidden:
                offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')} {used}")

    assert not offenders, f"arch 1.x domain names still used: {offenders}"


async def test_a_lost_registry_save_is_repaired_on_the_next_start(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """An entry at version 3 whose entities were never re-keyed is put right on the next start."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, minor_version=1, data=config_entry_v3_data
    )
    entry.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    stranded = registry.async_get_or_create(
        "sensor", DOMAIN, _legacy("eco2"), config_entry=entry, device_id=device_id
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        registry.async_get(stranded.entity_id).unique_id
        == f"{DOMAIN}-{SERIAL_NOWPLUS}-eco2"
    )


async def test_an_entry_without_a_domain_still_gets_its_entities_re_keyed(
    hass: HomeAssistant, config_entry_v1_data: dict[str, Any]
) -> None:
    """An entry without a domain still gets its entities re-keyed: that runs first."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data=config_entry_v1_data)
    entry.add_to_hass(hass)

    device_id = _register_device(hass, entry, SERIAL_NOWPLUS)
    registry = er.async_get(hass)
    stranded = registry.async_get_or_create(
        "sensor", DOMAIN, _legacy("tvoc"), config_entry=entry, device_id=device_id
    )

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert (
        registry.async_get(stranded.entity_id).unique_id
        == f"{DOMAIN}-{SERIAL_NOWPLUS}-tvoc"
    )


# ---------------------------------------------------------------------------
# The AQI entities of an entry created while they were disabled by default
# ---------------------------------------------------------------------------

SERIAL_ONE_DEVICE = "SER-0000-0001"


def _seed_disabled_entities(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    disabled_by: er.RegistryEntryDisabler,
    measures: tuple[str, ...] = ("aqi_value", "aqi_value-index"),
) -> dict[str, str]:
    """Put the named measures of the one-device fixture in the registry, disabled."""
    device_id = _register_device(hass, entry, SERIAL_ONE_DEVICE)
    registry = er.async_get(hass)
    return {
        measure: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}-{SERIAL_ONE_DEVICE}-{measure}",
            config_entry=entry,
            device_id=device_id,
            disabled_by=disabled_by,
            suggested_object_id=f"seeded_{index}_{measure.replace('-', '_')}",
        ).entity_id
        for index, measure in enumerate(measures)
    }


def _v4_entry(
    config_entry_v3_data: dict[str, Any], *, version: int = 4, minor_version: int = 1
) -> MockConfigEntry:
    """An entry as the released minor of its version stored it."""
    data = dict(config_entry_v3_data)
    if version == 4:
        data[CONF_AUTH_MODE] = AUTH_MODE_PASSWORD
    return MockConfigEntry(
        domain=DOMAIN,
        version=version,
        minor_version=minor_version,
        data=data,
        options={CONF_INDEX: True},
    )


async def test_a_version_4_1_entry_gets_its_integration_disabled_aqi_enabled(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Migrating 4.1 enables both AQI entities that the integration disabled."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is None
        assert hass.states.get(entity_id) is not None


async def test_enabling_the_aqi_entities_writes_none_of_their_entity_ids(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Enabling the integration-disabled AQI entities writes none of their entity_ids at any level."""
    caplog.set_level(logging.DEBUG)
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is None
    for record in caplog.records:
        if not record.name.startswith("custom_components.radoff"):
            continue
        for entity_id in seeded.values():
            assert entity_id not in record.getMessage()


async def test_a_version_4_1_entry_that_disables_new_entities_keeps_its_aqi_disabled(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Migrating 4.1 leaves the AQI disabled when the entry disables new entities."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, pref_disable_new_entities=True)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_an_aqi_entity_the_user_disabled_stays_disabled(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """Migrating 4.1 leaves an AQI entity the user disabled alone."""
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.USER)

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.USER


async def test_the_disabled_radon_averages_stay_disabled(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """Migrating 4.1 enables only the AQI, not the other disabled-by-default entities."""
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(
        hass,
        entry,
        er.RegistryEntryDisabler.INTEGRATION,
        measures=("radon_average_7d", "radon_average_30d"),
    )

    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_a_version_3_entry_reaches_the_current_minor_with_the_aqi_enabled(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """A version 3 entry is migrated in one pass and ends with its AQI enabled."""
    entry = _v4_entry(config_entry_v3_data, version=3)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    )
    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is None


async def test_a_second_run_of_the_migration_writes_nothing(
    hass: HomeAssistant, config_entry_v3_data: dict[str, Any]
) -> None:
    """Migrating an entry already at the current minor touches no registry entry."""
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)
    assert await async_migrate_entry(hass, entry)

    registry = er.async_get(hass)
    for entity_id in seeded.values():
        registry.async_update_entity(
            entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )
    events: list[Any] = []
    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, events.append)

    assert await async_migrate_entry(hass, entry)
    await hass.async_block_till_done()

    assert events == []
    for entity_id in seeded.values():
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_enabling_the_aqi_reloads_the_entry_once_and_it_stays_loaded(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The reload Home Assistant schedules after the enabling runs once and ends LOADED."""
    patch_authenticate_user(monkeypatch, result=auth_result(make_id_token([DOMAIN_ID])))
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = _v4_entry(config_entry_v3_data)
    entry.add_to_hass(hass)
    seeded = _seed_disabled_entities(hass, entry, er.RegistryEntryDisabler.INTEGRATION)
    setups: list[RadoffCoordinator] = []
    original = RadoffCoordinator.async_config_entry_first_refresh

    async def _counting(self: RadoffCoordinator) -> None:
        setups.append(self)
        await original(self)

    monkeypatch.setattr(
        RadoffCoordinator, "async_config_entry_first_refresh", _counting
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()

    assert len(setups) == 2
    assert entry.state is ConfigEntryState.LOADED
    for entity_id in seeded.values():
        assert hass.states.get(entity_id) is not None
