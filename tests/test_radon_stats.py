"""
Averages and peak of the radon concentration, computed from hourly statistics
and read after every answered poll from each Sense's radon sensor statistics.

Covers: window boundaries, the 24-hour peak, the recorder read, renamed,
disabled or unrecorded sensors, display units, database failures, poll triggers.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
import requests
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from sqlalchemy.exc import OperationalError
from pytest_homeassistant.common import MockConfigEntry, async_mock_service
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.radoff.const import DOMAIN
from custom_components.radoff import coordinator as coordinator_module
from custom_components.radoff.radon import HourlyRadon, RadonStats, compute_radon_stats

from .conftest import (
    BASE_URL,
    auth_result,
    load_devices_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
)

if TYPE_CHECKING:
    from homeassistant.components.recorder import Recorder
    from homeassistant.core import HomeAssistant

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _row(age: timedelta, mean: float | None, peak: float | None = None) -> HourlyRadon:
    return HourlyRadon(start=NOW - age, mean=mean, max=peak)


def test_empty_rows_give_no_stats() -> None:
    """No rows leave every statistic unset and the annual hour count at zero."""
    assert compute_radon_stats([], NOW) == RadonStats(
        average_24h=None,
        average_7d=None,
        average_30d=None,
        average_annual=None,
        peak_24h=None,
        hours_annual=0,
    )


def test_windows_take_only_their_hours() -> None:
    """Each window averages the rows no older than its length and no others."""
    rows = [
        _row(timedelta(hours=1), 10.0),
        _row(timedelta(days=3), 20.0),
        _row(timedelta(days=20), 30.0),
        _row(timedelta(days=200), 40.0),
    ]

    stats = compute_radon_stats(rows, NOW)

    assert stats.average_24h == 10.0
    assert stats.average_7d == 15.0
    assert stats.average_30d == 20.0
    assert stats.average_annual == 25.0
    assert stats.hours_annual == 4


def test_a_row_exactly_on_the_window_edge_is_inside() -> None:
    """A row starting exactly one window ago belongs to that window."""
    rows = [_row(timedelta(hours=24), 10.0), _row(timedelta(hours=24, seconds=1), 99.0)]

    assert compute_radon_stats(rows, NOW).average_24h == 10.0


def test_peak_is_the_highest_hourly_max_in_24h() -> None:
    """The peak is the largest hourly maximum of the last 24 hours only."""
    rows = [
        _row(timedelta(hours=2), 10.0, 14.0),
        _row(timedelta(hours=5), 11.0, 30.0),
        _row(timedelta(days=2), 12.0, 500.0),
    ]

    assert compute_radon_stats(rows, NOW).peak_24h == 30.0


def test_rows_without_mean_are_skipped() -> None:
    """A row with no mean adds neither to an average nor to the hour count."""
    rows = [
        _row(timedelta(hours=1), 10.0),
        _row(timedelta(hours=2), None),
        _row(timedelta(hours=3), 20.0),
    ]

    stats = compute_radon_stats(rows, NOW)

    assert stats.average_24h == 15.0
    assert stats.hours_annual == 2


def test_rows_without_max_do_not_set_the_peak() -> None:
    """With no hourly maximum in the last 24 hours the peak stays unset."""
    rows = [_row(timedelta(hours=1), 10.0, None)]

    stats = compute_radon_stats(rows, NOW)

    assert stats.peak_24h is None
    assert stats.average_24h == 10.0


def test_rows_older_than_a_year_are_ignored() -> None:
    """A row older than 365 days counts in no window."""
    rows = [_row(timedelta(days=366), 50.0, 50.0)]

    assert compute_radon_stats(rows, NOW) == compute_radon_stats([], NOW)


def test_a_window_without_rows_is_unset() -> None:
    """A window holding no row is unset even when a longer one has some."""
    stats = compute_radon_stats([_row(timedelta(days=100), 40.0)], NOW)

    assert stats.average_24h is None
    assert stats.average_7d is None
    assert stats.average_30d is None
    assert stats.average_annual == 40.0


SENSE_SERIAL = "SNS-0000-0001"
NOWPLUS_SERIAL = "SER-0000-0001"
RADON_UNIQUE_ID = f"{DOMAIN}-{SENSE_SERIAL}-radon_bqm3"
RADON_ENTITY_ID = "sensor.bedroom_radon"

# Hourly rows that give every statistic a value when they are read.
RECORDED_HOURS = {timedelta(hours=1): (100.0, 150.0)}

NO_STATS = RadonStats(
    average_24h=None,
    average_7d=None,
    average_30d=None,
    average_annual=None,
    peak_24h=None,
    hours_annual=0,
)


async def _setup(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    fixture: str = "devices_sense.json",
) -> MockConfigEntry:
    """Set one entry up against `fixture` as the device list."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    register_devices(requests_mock, load_devices_fixture(fixture))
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


def _radon_entity_id(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, RADON_UNIQUE_ID
    )
    assert entity_id is not None
    return entity_id


async def _import_hours(
    hass: HomeAssistant,
    entity_id: str,
    hours: dict[timedelta, tuple[float, float]],
    unit: str = "Bq/m³",
) -> None:
    """Import one hourly `(mean, max)` row per age, as the sensor recorder writes them."""
    top_of_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.ARITHMETIC,
        has_sum=False,
        name=None,
        source="recorder",
        statistic_id=entity_id,
        unit_class="radiation_concentration",
        unit_of_measurement=unit,
    )
    rows = [
        StatisticData(start=top_of_hour - age, mean=mean, min=mean, max=peak)
        for age, (mean, peak) in sorted(hours.items(), reverse=True)
    ]
    async_import_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Messages at WARNING or above from this integration's loggers."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name.startswith("custom_components.radoff")
    ]


async def test_stats_come_from_the_radon_long_term_statistics(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense's stats are the hourly means and maxima its radon sensor recorded."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(
        hass,
        _radon_entity_id(hass),
        {
            timedelta(hours=1): (100.0, 150.0),
            timedelta(hours=3): (200.0, 260.0),
            timedelta(days=3): (400.0, 900.0),
            timedelta(days=20): (50.0, 60.0),
        },
    )

    radon_stats = entry.runtime_data.radon_stats
    await radon_stats.async_refresh()

    stats = radon_stats.data[SENSE_SERIAL]
    assert stats.average_24h == 150.0
    assert stats.peak_24h == 260.0
    assert stats.average_7d == pytest.approx(700.0 / 3)
    assert stats.average_30d == 187.5
    assert stats.average_annual == 187.5
    assert stats.hours_annual == 4


async def test_renamed_radon_entity_is_still_found(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The radon sensor is found by its unique_id after its entity_id is changed."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    er.async_get(hass).async_update_entity(
        _radon_entity_id(hass), new_entity_id="sensor.cellar_radon"
    )
    await hass.async_block_till_done()
    await _import_hours(hass, "sensor.cellar_radon", {timedelta(hours=1): (80.0, 90.0)})

    radon_stats = entry.runtime_data.radon_stats
    await radon_stats.async_refresh()

    assert radon_stats.data[SENSE_SERIAL].average_24h == 80.0


async def test_display_unit_pci_l_keeps_stats_in_bq_m3(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Statistics recorded in pCi/L, the radon sensor's display unit, come out in Bq/m³."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    entity_id = _radon_entity_id(hass)
    er.async_get(hass).async_update_entity_options(
        entity_id, "sensor", {"unit_of_measurement": "pCi/L"}
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["unit_of_measurement"] == "pCi/L"
    await _import_hours(hass, entity_id, {timedelta(hours=1): (2.0, 3.0)}, unit="pCi/L")

    radon_stats = entry.runtime_data.radon_stats
    await radon_stats.async_refresh()

    stats = radon_stats.data[SENSE_SERIAL]
    assert stats.average_24h == pytest.approx(74.0)
    assert stats.peak_24h == pytest.approx(111.0)


async def test_no_statistics_gives_no_stats_and_no_warning(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A radon sensor without statistics gets unset stats and no WARNING, refresh after refresh."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    radon_stats = entry.runtime_data.radon_stats

    await radon_stats.async_refresh()
    await radon_stats.async_refresh()

    assert radon_stats.last_update_success
    assert radon_stats.data == {SENSE_SERIAL: NO_STATS}
    assert _warnings(caplog) == []


async def test_now_plus_gets_no_radon_stats(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device whose schema has no radon gets no entry in the stats, from setup on."""
    entry = await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        "devices_one_device.json",
    )

    assert entry.runtime_data.radon_stats.data == {}


async def test_without_recorder_the_sense_is_left_out(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without the recorder no Sense gets stats, and the refresh writes no WARNING."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    radon_stats = entry.runtime_data.radon_stats

    await radon_stats.async_refresh()

    assert radon_stats.last_update_success
    assert radon_stats.data == {}
    assert _warnings(caplog) == []


async def test_a_radon_sensor_missing_from_the_registry_is_left_out(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Sense whose radon sensor is not in the registry gets no stats and no WARNING."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    er.async_get(hass).async_remove(_radon_entity_id(hass))
    await hass.async_block_till_done()
    radon_stats = entry.runtime_data.radon_stats

    await radon_stats.async_refresh()

    assert radon_stats.last_update_success
    assert radon_stats.data == {}
    assert _warnings(caplog) == []


async def test_the_line_on_a_radon_sensor_missing_from_the_registry_names_the_device_by_its_last_four(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on a Sense whose radon sensor is not in the registry has the serial's last four characters only."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    er.async_get(hass).async_remove(_radon_entity_id(hass))
    await hass.async_block_till_done()

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.coordinator"):
        await entry.runtime_data.radon_stats.async_refresh()

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
        and "Radon statistics skipped" in record.getMessage()
    ]
    assert len(lines) == 1
    assert "...0001" in lines[0]
    assert SENSE_SERIAL not in lines[0]


async def test_setting_a_reference_level_notifies_the_listeners(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A reference level set for a Sense is kept under its serial and pushed to listeners."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    radon_stats = entry.runtime_data.radon_stats
    listener = Mock()
    radon_stats.async_add_listener(listener)

    radon_stats.set_reference_level(SENSE_SERIAL, 200)

    assert radon_stats.reference_levels == {SENSE_SERIAL: 200}
    listener.assert_called_once_with()


async def test_a_disabled_radon_sensor_gives_no_stats_despite_its_history(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A radon sensor disabled after recording gets unset stats, its history ignored."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    entity_id = _radon_entity_id(hass)
    await _import_hours(hass, entity_id, RECORDED_HOURS)
    er.async_get(hass).async_update_entity(
        entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    radon_stats = entry.runtime_data.radon_stats

    await radon_stats.async_refresh()

    assert radon_stats.data == {SENSE_SERIAL: NO_STATS}


@pytest.mark.parametrize(
    "recorder_config", [{"exclude": {"entities": [RADON_ENTITY_ID]}}]
)
async def test_a_radon_sensor_excluded_from_the_recorder_gives_no_stats(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A radon sensor the recorder excludes gets unset stats, history in the database ignored."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    assert _radon_entity_id(hass) == RADON_ENTITY_ID
    await _import_hours(hass, RADON_ENTITY_ID, RECORDED_HOURS)
    radon_stats = entry.runtime_data.radon_stats

    await radon_stats.async_refresh()

    assert radon_stats.data == {SENSE_SERIAL: NO_STATS}


async def test_a_failing_database_logs_one_error_and_recovers(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A run of failed reads writes one ERROR without traceback, then INFO on recovery."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    radon_stats = entry.runtime_data.radon_stats
    failure = OperationalError("SELECT", {}, Exception("database is locked"))
    caplog.clear()

    with patch.object(
        coordinator_module, "statistics_during_period", side_effect=failure
    ):
        for _ in range(3):
            await radon_stats.async_refresh()
            assert not radon_stats.last_update_success
    await radon_stats.async_refresh()

    records = [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
        and record.levelno >= logging.INFO
    ]
    assert [record.levelno for record in records] == [logging.ERROR, logging.INFO]
    assert records[0].exc_info is None
    assert radon_stats.last_update_success
    assert radon_stats.data[SENSE_SERIAL].average_24h == 100.0


async def test_an_unreadable_database_fails_with_a_translated_error_without_its_sql(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A failed database read raises the translated error, which carries no SQL."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    radon_stats = entry.runtime_data.radon_stats
    failure = OperationalError("SELECT secret FROM t", {}, Exception("locked"))

    with patch.object(
        coordinator_module, "statistics_during_period", side_effect=failure
    ):
        await radon_stats.async_refresh()

    raised = radon_stats.last_exception
    assert raised.translation_domain == DOMAIN
    assert raised.translation_key == "recorder_unreadable"
    assert not raised.translation_placeholders
    assert "SELECT" not in str(raised)
    assert str(raised).startswith("The Home Assistant recorder database")


async def _poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Run one poll of the main coordinator and whatever it starts in the background."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_radon_stats_have_no_schedule_of_their_own(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The radon stats coordinator has no update interval: the polls drive it."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    assert entry.runtime_data.radon_stats.update_interval is None


async def test_a_successful_poll_recomputes_the_radon_stats(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Statistics recorded after setup show up once a poll the API answers ends."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)

    await _poll(hass, entry)

    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.radon_stats.data[SENSE_SERIAL].average_24h == 100.0


async def test_a_failed_poll_leaves_the_radon_stats_as_they_were(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll that fails does not recompute the radon stats."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    requests_mock.get(
        f"{BASE_URL}/data/devices", exc=requests.exceptions.ConnectionError
    )

    await _poll(hass, entry)

    assert not entry.runtime_data.last_update_success
    assert entry.runtime_data.radon_stats.data == {SENSE_SERIAL: NO_STATS}


async def test_a_rate_limited_poll_leaves_the_radon_stats_as_they_were(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll skipped on a 429 does not recompute the radon stats."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    register_devices(requests_mock, {"message": "Too Many Requests"}, status_code=429)

    await _poll(hass, entry)

    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.radon_stats.data == {SENSE_SERIAL: NO_STATS}


async def test_the_recompute_does_not_hold_the_poll(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll ends while the recompute it started is still running."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    radon_stats = entry.runtime_data.radon_stats
    started = asyncio.Event()
    release = asyncio.Event()

    async def _held_update() -> dict[str, RadonStats]:
        started.set()
        await release.wait()
        return {}

    monkeypatch.setattr(radon_stats, "_async_update_data", _held_update)

    async with asyncio.timeout(5):
        await entry.runtime_data.async_refresh()
        await started.wait()
    assert not release.is_set()

    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_sense_back_in_the_registry_gets_its_stats_from_the_same_poll(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    hass_ws_client: Any,
) -> None:
    """A Sense removed from the registry and polled again has its stats after that poll."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    payload = load_devices_fixture("devices_sense.json")
    payload["devices"] = []
    register_devices(requests_mock, payload)
    await _poll(hass, entry)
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

    register_devices(requests_mock, load_devices_fixture("devices_sense.json"))
    await _poll(hass, entry)

    assert _radon_entity_id(hass) == RADON_ENTITY_ID
    assert entry.runtime_data.radon_stats.data[SENSE_SERIAL].average_24h == 100.0
    assert hass.states.get(STAT_ENTITY_IDS["radon_average_24h"]).state == "100.0"


STAT_ENTITY_IDS = {
    "radon_average_24h": "sensor.bedroom_radon_24h_average",
    "radon_average_7d": "sensor.bedroom_radon_7_day_average",
    "radon_average_30d": "sensor.bedroom_radon_30_day_average",
    "radon_average_annual": "sensor.bedroom_radon_annual_average_indicative",
    "radon_peak_24h": "sensor.bedroom_radon_24h_peak",
}
DISABLED_BY_DEFAULT = {"radon_average_7d", "radon_average_30d"}


def _stat_entity_id(hass: HomeAssistant, key: str, serial: str = SENSE_SERIAL) -> str:
    """The entity_id the registry holds for the stat sensor `key` of `serial`."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{serial}-{key}"
    )
    assert entity_id is not None
    return entity_id


async def test_sense_gets_five_radon_stat_sensors(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense gets the five stat sensors, in Bq/m³ with no device class and a precision of zero."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    registry = er.async_get(hass)

    for key, entity_id in STAT_ENTITY_IDS.items():
        assert _stat_entity_id(hass, key) == entity_id
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert entry.translation_key == key
        assert entry.original_device_class is None
        assert entry.unit_of_measurement == "Bq/m³"
        assert "suggested_unit_of_measurement" not in entry.options.get(
            "sensor.private", {}
        )
        assert entry.device_id == registry.async_get(RADON_ENTITY_ID).device_id
        if key not in DISABLED_BY_DEFAULT:
            state = hass.states.get(entity_id)
            assert state is not None
            assert state.attributes["state_class"] == "measurement"
            assert entry.options["sensor"]["suggested_display_precision"] == 0


async def test_a_device_without_radon_gets_no_radon_stat_sensors(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device whose schema has no radon gets none of the stat sensors."""
    await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        "devices_one_device.json",
    )

    stat_ids = [
        entry.entity_id
        for entry in er.async_get(hass).entities.values()
        if entry.unique_id.rsplit("-", 1)[-1] in STAT_ENTITY_IDS
    ]
    assert stat_ids == []


async def test_seven_and_thirty_day_averages_are_disabled_by_default(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Only the 7-day and 30-day averages are created disabled."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    registry = er.async_get(hass)

    for key, entity_id in STAT_ENTITY_IDS.items():
        entry = registry.async_get(entity_id)
        assert entry is not None
        if key in DISABLED_BY_DEFAULT:
            assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert hass.states.get(entity_id) is None
        else:
            assert entry.disabled_by is None
            assert hass.states.get(entity_id) is not None


async def test_stat_sensors_show_the_computed_values(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The stat sensors show the averages and the peak the stats coordinator computed."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(
        hass,
        _radon_entity_id(hass),
        {timedelta(hours=1): (100.0, 150.0), timedelta(hours=3): (200.0, 260.0)},
    )

    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(STAT_ENTITY_IDS["radon_average_24h"]).state == "150.0"
    assert hass.states.get(STAT_ENTITY_IDS["radon_average_annual"]).state == "150.0"
    assert hass.states.get(STAT_ENTITY_IDS["radon_peak_24h"]).state == "260.0"


async def test_us_unit_system_keeps_stats_in_bq_m3(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """On a US customary install the stat sensors still read in Bq/m³."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)

    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()

    for key in ("radon_average_24h", "radon_average_annual", "radon_peak_24h"):
        state = hass.states.get(STAT_ENTITY_IDS[key])
        assert state is not None
        assert state.attributes["unit_of_measurement"] == "Bq/m³"
    assert hass.states.get(STAT_ENTITY_IDS["radon_average_24h"]).state == "100.0"


@pytest.mark.parametrize("target_kind", ["device_id", "area_id"])
async def test_a_native_radon_changed_trigger_on_a_sense_fires_once_per_poll(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    target_kind: str,
) -> None:
    """A radon trigger on the Sense's device or area fires for its radon, not for its statistics."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, RECORDED_HOURS)
    await _poll(hass, entry)
    average = STAT_ENTITY_IDS["radon_average_24h"]
    assert hass.states.get(average).state == "100.0"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SENSE_SERIAL), entry.entry_id
    )
    assert device is not None
    area = ar.async_get(hass).async_create("Bedroom")
    dr.async_get(hass).async_update_device(device.id, area_id=area.id)
    target = (
        {"device_id": device.id} if target_kind == "device_id" else {"area_id": area.id}
    )
    calls = async_mock_service(hass, "test", "automation")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "trigger": {
                    "trigger": "air_quality.radon_changed",
                    "target": target,
                    "options": {"threshold": {"type": "any"}},
                },
                "action": {
                    "action": "test.automation",
                    "data": {"entity_id": "{{ trigger.entity_id }}"},
                },
            }
        },
    )
    await hass.async_block_till_done()
    assert not calls

    await _import_hours(
        hass,
        RADON_ENTITY_ID,
        {timedelta(hours=1): (100.0, 150.0), timedelta(hours=2): (200.0, 260.0)},
    )
    payload = load_devices_fixture("devices_sense.json")
    payload["devices"][0]["telemetry"]["radon_bqm3"] = 350.0
    register_devices(requests_mock, payload)
    await _poll(hass, entry)

    assert hass.states.get(average).state == "150.0"
    assert hass.states.get(RADON_ENTITY_ID).state == "350.0"
    assert [call.data["entity_id"] for call in calls] == [RADON_ENTITY_ID]


async def test_annual_average_reports_days_with_data(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The annual average carries the days its hours cover, to one decimal; no other stat does."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    hours = {timedelta(hours=h): (100.0, 120.0) for h in range(1, 37)}
    await _import_hours(hass, _radon_entity_id(hass), hours)

    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()

    annual = hass.states.get(STAT_ENTITY_IDS["radon_average_annual"])
    assert annual is not None
    assert annual.attributes["days_with_data"] == 1.5
    for key in ("radon_average_24h", "radon_peak_24h"):
        state = hass.states.get(STAT_ENTITY_IDS[key])
        assert state is not None
        assert "days_with_data" not in state.attributes


def _assert_annual_average_unknown_without_days(hass: HomeAssistant) -> None:
    state = hass.states.get(STAT_ENTITY_IDS["radon_average_annual"])
    assert state is not None
    assert state.state == "unknown"
    assert "days_with_data" not in state.attributes


async def test_days_with_data_is_absent_without_statistics(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """With no statistics the annual average is unknown and has no `days_with_data`."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    _assert_annual_average_unknown_without_days(hass)


async def test_days_with_data_is_absent_when_the_radon_sensor_is_disabled(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A disabled radon sensor leaves the annual average unknown, with no `days_with_data`."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    er.async_get(hass).async_update_entity(
        _radon_entity_id(hass), disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()

    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()

    _assert_annual_average_unknown_without_days(hass)


async def test_days_with_data_is_absent_without_the_recorder(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """With no serial in the stats the annual average has no `days_with_data`."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    _assert_annual_average_unknown_without_days(hass)


async def test_stat_sensors_follow_the_connection_of_their_sense(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The stat sensors are unavailable while the Sense is disconnected, and back with their value after."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    await _poll(hass, entry)
    entity_id = STAT_ENTITY_IDS["radon_average_24h"]
    assert hass.states.get(entity_id).state == "100.0"

    payload = load_devices_fixture("devices_sense.json")
    payload["devices"][0]["connection_status"] = "disconnected"
    register_devices(requests_mock, payload)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    for key in ("radon_average_24h", "radon_average_annual", "radon_peak_24h"):
        assert hass.states.get(STAT_ENTITY_IDS[key]).state == "unavailable"

    payload["devices"][0]["connection_status"] = "connected"
    register_devices(requests_mock, payload)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "100.0"


async def test_stat_sensors_stay_available_while_the_api_is_down(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A failed poll leaves the stat sensors with their last values, the other entities down."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    await _poll(hass, entry)
    requests_mock.get(
        f"{BASE_URL}/data/devices", exc=requests.exceptions.ConnectionError
    )

    await _poll(hass, entry)

    assert not entry.runtime_data.last_update_success
    assert hass.states.get(_radon_entity_id(hass)).state == "unavailable"
    for key, value in (
        ("radon_average_24h", "100.0"),
        ("radon_average_annual", "100.0"),
        ("radon_peak_24h", "150.0"),
    ):
        assert hass.states.get(STAT_ENTITY_IDS[key]).state == value


async def test_stat_sensors_are_unavailable_when_the_sense_leaves_the_poll(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense missing from the poll takes its stat sensors down, like its other entities."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    payload = load_devices_fixture("devices_sense.json")
    payload["devices"] = []
    register_devices(requests_mock, payload)

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(STAT_ENTITY_IDS["radon_average_24h"])
    assert state is not None
    assert state.state == "unavailable"


async def test_stat_sensors_are_unknown_without_statistics(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """With no statistics recorded the enabled stat sensors are unknown, not unavailable."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    for key in ("radon_average_24h", "radon_average_annual", "radon_peak_24h"):
        state = hass.states.get(STAT_ENTITY_IDS[key])
        assert state is not None
        assert state.state == "unknown"


async def test_stat_sensors_are_unknown_when_the_serial_is_absent(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Without the recorder no serial has stats, and the stat sensors are unknown."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    assert entry.runtime_data.radon_stats.data == {}

    for key in ("radon_average_24h", "radon_average_annual", "radon_peak_24h"):
        state = hass.states.get(STAT_ENTITY_IDS[key])
        assert state is not None
        assert state.state == "unknown"


async def test_stat_sensors_are_unavailable_while_the_database_fails(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A failed statistics read makes the stat sensors unavailable until it recovers."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, _radon_entity_id(hass), RECORDED_HOURS)
    radon_stats = entry.runtime_data.radon_stats
    failure = OperationalError("SELECT", {}, Exception("database is locked"))

    with patch.object(
        coordinator_module, "statistics_during_period", side_effect=failure
    ):
        await radon_stats.async_refresh()
        await hass.async_block_till_done()
    entity_id = STAT_ENTITY_IDS["radon_average_24h"]
    assert hass.states.get(entity_id).state == "unavailable"

    await radon_stats.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "100.0"
