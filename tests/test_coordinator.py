"""
The poll cycle, end to end through a real config entry.

Covers: the nominal poll, firmware sync, degraded devices, failed cycles,
jitter, backoff, what a 429 does to the next cycle, the device types a poll
leaves out, and the schema load of a type first polled after setup.
Which status raises which error is the other half, in `test_api_transport.py`.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.radoff.api import (
    APIAuthError,
    APIKeyNotReadyError,
    APIRateLimitError,
    APIServerError,
    AuthChallengeRequiredError,
    AuthExpiredError,
    AuthInvalidError,
    AuthUnavailableError,
    RadoffDevice,
)
from custom_components.radoff.const import (
    CONF_DOMAIN_PREFIX,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ERROR_DOMAIN_ACCESS_DENIED,
    POLL_JITTER_FRACTION,
)
from custom_components.radoff.coordinator import RadoffCoordinator
from custom_components.radoff.redact import REDACTED

from .conftest import (
    auth_result,
    load_devices_fixture,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_measures_ranges,
)


# Same synthetic 429 body as `test_api_transport.py`: neither an `error` key
# nor a `Retry-After` header.
RATE_LIMIT_BODY = {"message": "Too Many Requests"}


async def _setup_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
) -> MockConfigEntry:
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
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _repoll(hass: HomeAssistant) -> None:
    """Run one more coordinator cycle against whatever is registered now."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_coordinator_without_a_domain_prefix_raises_config_entry_error(
    hass: HomeAssistant,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A coordinator built without a `domain_prefix` raises `ConfigEntryError`, not `KeyError`."""
    data = {k: v for k, v in config_entry_v3_data.items() if k != CONF_DOMAIN_PREFIX}
    entry = MockConfigEntry(domain=DOMAIN, data=data, version=3)
    entry.add_to_hass(hass)

    with pytest.raises(ConfigEntryError) as err:
        RadoffCoordinator(hass, entry)

    assert err.value.translation_key == "missing_domain_prefix"


async def test_poll_nominal_produces_expected_entities(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A nominal payload produces the expected entities, with unscaled values."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))

    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    temperature = hass.states.get("sensor.living_room_temperature")
    assert temperature is not None
    assert temperature.state == "20.9"
    assert temperature.attributes["unit_of_measurement"] == "°C"
    assert temperature.attributes["device_class"] == "temperature"

    temperature_index = hass.states.get("sensor.living_room_temperature_index")
    assert temperature_index is not None
    assert temperature_index.state == "good"  # 18.0 < 20.9 <= 27.0
    assert temperature_index.attributes["device_class"] == "enum"

    humidity = hass.states.get("sensor.living_room_humidity")
    assert humidity is not None
    assert humidity.state == "45.0"
    assert humidity.attributes["device_class"] == "humidity"

    assert hass.states.get("sensor.living_room_air_quality") is not None


async def test_the_device_registry_entry_carries_the_firmware_version(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """`firmware_version` reaches `device_info.sw_version` in the device registry."""
    from homeassistant.helpers import device_registry as dr

    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier(
        (DOMAIN, "SER-0000-0001"), entry.entry_id
    )

    assert device is not None
    assert device.sw_version == "0.3.1"


async def test_firmware_change_updates_the_device_registry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A firmware version that changes between polls reaches the registry's `sw_version`."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    upgraded = load_devices_fixture("devices_one_device.json")
    upgraded["devices"][0]["firmware_version"] = "0.4.0"
    register_devices(requests_mock, upgraded)
    await _repoll(hass)

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "SER-0000-0001"), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "0.4.0"


async def test_missing_firmware_keeps_the_registered_one(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A poll that carries no firmware version leaves the registered one in place."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    silent = load_devices_fixture("devices_one_device.json")
    silent["devices"][0]["firmware_version"] = None
    register_devices(requests_mock, silent)
    await _repoll(hass)

    assert entry.runtime_data.data.devices[0].firmware_version is None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "SER-0000-0001"), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "0.3.1"


async def test_a_reload_without_firmware_keeps_the_registered_one(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A reload whose poll carries no firmware version leaves the registered one in place."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    silent = load_devices_fixture("devices_one_device.json")
    silent["devices"][0]["firmware_version"] = None
    register_devices(requests_mock, silent)
    await _repoll(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.devices[0].firmware_version is None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "SER-0000-0001"), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "0.3.1"


async def test_poll_degraded_device_missing_from_the_list(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device present on setup but absent from a later poll goes unavailable."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    assert hass.states.get("sensor.living_room_temperature").state != "unavailable"

    register_devices(requests_mock, load_fixture("devices_empty.json"))
    await _repoll(hass)

    assert hass.states.get("sensor.living_room_temperature").state == "unavailable"


async def test_poll_degraded_missing_field_only_affects_that_reading(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A field missing from the telemetry block leaves its sibling entities untouched."""
    register_devices(requests_mock, load_devices_fixture("devices_missing_field.json"))

    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    temperature = hass.states.get("sensor.living_room_temperature")
    assert temperature is not None
    assert temperature.state == "unknown"

    humidity = hass.states.get("sensor.living_room_humidity")
    assert humidity is not None
    assert humidity.state == "45.0"


async def test_a_connected_device_without_telemetry_keeps_its_entities_available(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A `connected` device with `telemetry: null` keeps available entities, state `unknown`."""
    register_devices(requests_mock, load_devices_fixture("devices_no_telemetry.json"))

    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    assert entry.state is ConfigEntryState.LOADED
    temperature = hass.states.get("sensor.living_room_temperature")
    assert temperature is not None
    assert temperature.state == "unknown"
    assert "last_measured_at" not in temperature.attributes
    assert temperature.attributes["connection_status"] == "connected"

    coordinator = entry.runtime_data
    assert [device.stale for device in coordinator.data.devices] == [True]


async def test_a_device_falling_silent_only_affects_its_own_entities(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device falling silent keeps its last value and timestamp; the other one updates."""
    two_devices = load_devices_fixture("devices_two_devices.json")
    register_devices(requests_mock, two_devices)
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    bedroom_before = hass.states.get("sensor.bedroom_temperature")
    assert bedroom_before.state != "unavailable"
    measured_at_before = bedroom_before.attributes["last_measured_at"]

    silent = load_devices_fixture("devices_two_devices.json")
    silent["devices"][1]["telemetry"] = None
    register_devices(requests_mock, silent)
    await _repoll(hass)

    living_room = hass.states.get("sensor.living_room_temperature")
    assert living_room is not None
    assert living_room.state != "unavailable"

    bedroom = hass.states.get("sensor.bedroom_temperature")
    assert bedroom is not None
    assert bedroom.state == bedroom_before.state
    assert bedroom.attributes["last_measured_at"] == measured_at_before
    # The device that did report has moved on: the two timestamps are the
    # evidence that one value is fresh and the other is being remembered.
    assert living_room.attributes["last_measured_at"] != measured_at_before


async def test_a_5xx_costs_the_whole_cycle(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 5xx costs the whole cycle: every entity goes unavailable."""
    register_devices(requests_mock, load_devices_fixture("devices_two_devices.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    assert hass.states.get("sensor.bedroom_temperature").state != "unavailable"

    register_devices(
        requests_mock, {"message": "Internal Server Error"}, status_code=500
    )
    await _repoll(hass)

    assert hass.states.get("sensor.living_room_temperature").state == "unavailable"
    assert hass.states.get("sensor.bedroom_temperature").state == "unavailable"


async def test_a_status_outside_the_taxonomy_costs_the_whole_cycle(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A status the taxonomy does not classify costs the whole cycle, like a 5xx."""
    register_devices(requests_mock, load_devices_fixture("devices_two_devices.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    assert hass.states.get("sensor.bedroom_temperature").state != "unavailable"

    register_devices(requests_mock, {"error": "teapot"}, status_code=418)
    await _repoll(hass)

    assert hass.states.get("sensor.living_room_temperature").state == "unavailable"
    assert hass.states.get("sensor.bedroom_temperature").state == "unavailable"


async def test_a_403_stops_the_entry_instead_of_retrying_forever(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 403 stops the entry with `ConfigEntryError`, and opens no re-auth prompt."""
    register_devices(
        requests_mock,
        load_fixture("errors/devices_foreign_domain.json"),
        status_code=403,
    )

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

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == ERROR_DOMAIN_ACCESS_DENIED
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_a_leftover_base_url_option_is_ignored(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An entry still carrying `base_url` in its options polls the default host."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))

    patch_authenticate_user(
        monkeypatch,
        result=auth_result(make_id_token(["aaaaaaaa-0000-0000-0000-000000000001"])),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options={"generate_index": True, "base_url": "https://api.example.invalid"},
        version=3,
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.living_room_temperature").state == "20.9"
    assert {request.netloc for request in requests_mock.request_history} == {
        urlsplit(DEFAULT_BASE_URL).netloc
    }


def _make_coordinator(
    hass: HomeAssistant,
    config_entry_v3_data: dict[str, Any],
    *,
    entry_id: str,
    options: dict[str, Any] | None = None,
) -> RadoffCoordinator:
    """Build a coordinator on a real entry, without ever polling with it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=config_entry_v3_data,
        options=options or {"generate_index": True},
        version=3,
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    return RadoffCoordinator(hass, entry)


def _next_delay(
    coordinator: RadoffCoordinator, monkeypatch: pytest.MonkeyPatch
) -> float:
    """Return the delay, in seconds, this coordinator's next refresh asks for."""
    seen: list[float] = []
    monkeypatch.setattr(
        DataUpdateCoordinator,
        "_schedule_refresh",
        lambda self: seen.append(self.update_interval.total_seconds()),
    )
    coordinator._schedule_refresh()  # noqa: SLF001
    return seen[0]


async def test_two_coordinators_created_together_do_not_poll_together(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Two coordinators created in the same instant ask for different delays."""
    first = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")
    second = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-two")

    assert first.poll_jitter != second.poll_jitter
    assert _next_delay(first, monkeypatch) != _next_delay(second, monkeypatch)


async def test_the_offset_never_shortens_the_interval_below_what_was_asked(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The offset is added, never subtracted: the delay stays in [interval, +10%)."""
    coordinator = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")

    delay = _next_delay(coordinator, monkeypatch)

    assert DEFAULT_SCAN_INTERVAL <= delay
    assert delay < DEFAULT_SCAN_INTERVAL * (1 + POLL_JITTER_FRACTION)


async def test_the_offset_of_an_entry_survives_a_restart(
    hass: HomeAssistant,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The same entry gets the same offset every time it is set up."""
    before = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")
    after = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")

    assert before.poll_jitter == after.poll_jitter


async def test_a_long_backoff_pushes_only_the_next_cycle_out(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A backoff longer than the interval delays one cycle, and leaves `update_interval` alone."""
    coordinator = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")
    nominal = coordinator.update_interval

    coordinator._rate_limit_delay = DEFAULT_SCAN_INTERVAL * 3.0  # noqa: SLF001

    assert _next_delay(coordinator, monkeypatch) == DEFAULT_SCAN_INTERVAL * 3.0
    assert coordinator.update_interval == nominal

    assert _next_delay(coordinator, monkeypatch) < DEFAULT_SCAN_INTERVAL * 1.5


async def test_a_short_backoff_does_not_pull_the_next_cycle_forward(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A backoff shorter than the remaining wait does not pull the next cycle forward."""
    coordinator = _make_coordinator(hass, config_entry_v3_data, entry_id="entry-one")

    coordinator._rate_limit_delay = 5.0  # noqa: SLF001

    assert _next_delay(coordinator, monkeypatch) >= DEFAULT_SCAN_INTERVAL


async def test_a_429_skips_the_cycle_without_making_entities_unavailable(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 429 skips the cycle: the entities keep the previous readings and stay available."""
    register_devices(requests_mock, load_devices_fixture("devices_two_devices.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    before_state = hass.states.get("sensor.bedroom_temperature")
    before = before_state.state
    measured_at_before = before_state.attributes["last_measured_at"]
    assert before != "unavailable"

    register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
    await _repoll(hass)

    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    assert coordinator.last_update_success is True
    assert hass.states.get("sensor.bedroom_temperature").state == before
    assert hass.states.get("sensor.living_room_temperature").state != "unavailable"

    # Nothing about the rate limit reads as the device being gone.
    bedroom = hass.states.get("sensor.bedroom_temperature")
    assert bedroom.attributes["connection_status"] == "connected"
    assert bedroom.attributes["last_measured_at"] == measured_at_before

    register_devices(requests_mock, load_devices_fixture("devices_two_devices.json"))
    await _repoll(hass)

    assert hass.states.get("sensor.bedroom_temperature").state == before
    assert coordinator.last_update_success is True


async def test_a_429_on_the_very_first_poll_retries_the_setup(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 429 on the very first poll sends the entry to `setup_retry`: there is nothing to keep."""
    register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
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

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


# ---------------------------------------------------------------------------
# What a failing cloud writes to the log
# ---------------------------------------------------------------------------

COORDINATOR_LOGGER = "custom_components.radoff.coordinator"


def _records(
    caplog: pytest.LogCaptureFixture, level: int, *, logger: str | None = None
) -> list[logging.LogRecord]:
    """Return the records at exactly `level` from the integration's loggers."""
    return [
        record
        for record in caplog.records
        if record.levelno == level
        and (
            record.name == logger
            if logger
            else record.name.startswith("custom_components.radoff")
        )
    ]


async def test_consecutive_failures_log_one_error(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three failed cycles in a row write one ERROR from the coordinator and no WARNING."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    requests_mock.get(
        f"{DEFAULT_BASE_URL}/data/devices", exc=requests.exceptions.ConnectionError
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        for _ in range(3):
            await _repoll(hass)

    assert len(_records(caplog, logging.ERROR, logger=COORDINATOR_LOGGER)) == 1
    assert not _records(caplog, logging.WARNING)


async def test_the_one_error_carries_the_scrubbed_text(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The ERROR names the failure and holds back the domain the exception quotes."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    prefix = config_entry_v3_data[CONF_DOMAIN_PREFIX]

    requests_mock.get(
        f"{DEFAULT_BASE_URL}/data/devices",
        exc=requests.exceptions.ConnectionError(f"no route for domain {prefix}"),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        await _repoll(hass)

    (error,) = _records(caplog, logging.ERROR, logger=COORDINATOR_LOGGER)
    assert "Radoff could not be reached" in error.getMessage()
    assert prefix not in error.getMessage()
    assert str(entry.runtime_data.last_exception).startswith(
        "Radoff could not be reached"
    )


@pytest.mark.parametrize("language", ["en", "it"])
async def test_the_error_of_three_failed_cycles_reads_in_english_and_scrubbed(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    language: str,
) -> None:
    """Home Assistant's one ERROR holds the English text, scrubbed, not the bare key."""
    hass.config.language = language
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    prefix = config_entry_v3_data[CONF_DOMAIN_PREFIX]

    requests_mock.get(
        f"{DEFAULT_BASE_URL}/data/devices",
        exc=requests.exceptions.ConnectionError(f"no route for domain {prefix}"),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        for _ in range(3):
            await _repoll(hass)

    (error,) = _records(caplog, logging.ERROR, logger=COORDINATOR_LOGGER)
    assert error.getMessage() == (
        f"Error fetching {DOMAIN} ({entry.entry_id}) data: "
        f"Radoff could not be reached: no route for domain {REDACTED}"
    )


UNSCRUBBED = "boom for home1234"
SCRUBBED = f"boom for {REDACTED}"

# Each failure the coordinator tells apart: what the client raises, what comes
# out, the key, and the placeholders (`error` is the scrubbed text).
FAILURES = [
    (TimeoutError(), UpdateFailed, "update_timeout", {"seconds": "24.0"}),
    (
        requests.exceptions.Timeout(UNSCRUBBED),
        UpdateFailed,
        "request_timeout",
        {"error": SCRUBBED},
    ),
    (
        AuthChallengeRequiredError("NEW_PASSWORD_REQUIRED"),
        ConfigEntryAuthFailed,
        "auth_challenge_required",
        {"error": "Cognito requires an unsupported challenge: NEW_PASSWORD_REQUIRED"},
    ),
    (
        AuthInvalidError(UNSCRUBBED),
        ConfigEntryAuthFailed,
        "auth_invalid",
        {"error": SCRUBBED},
    ),
    (AuthExpiredError(UNSCRUBBED), UpdateFailed, "auth_expired", {"error": SCRUBBED}),
    (
        AuthUnavailableError(UNSCRUBBED),
        UpdateFailed,
        "auth_unavailable",
        {"error": SCRUBBED},
    ),
    (
        APIKeyNotReadyError(UNSCRUBBED),
        UpdateFailed,
        "api_key_not_ready",
        {"error": SCRUBBED},
    ),
    (APIServerError(UNSCRUBBED), UpdateFailed, "server_error", {"error": SCRUBBED}),
    (APIAuthError(UNSCRUBBED), UpdateFailed, "auth_error", {"error": SCRUBBED}),
    (
        requests.exceptions.ConnectionError(UNSCRUBBED),
        UpdateFailed,
        "connection_error",
        {"error": SCRUBBED},
    ),
    (
        RuntimeError(UNSCRUBBED),
        UpdateFailed,
        "unexpected_error",
        {"error": SCRUBBED},
    ),
    (
        APIRateLimitError(UNSCRUBBED, retry_after=5.0),
        UpdateFailed,
        "rate_limited",
        {"error": SCRUBBED},
    ),
]


@pytest.mark.parametrize(
    ("raised", "expected_type", "key", "placeholders"),
    FAILURES,
    ids=[key for _, _, key, _ in FAILURES],
)
async def test_every_raised_update_failed_is_translated(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    config_entry_v3_data: dict[str, Any],
    raised: Exception,
    expected_type: type[Exception],
    key: str,
    placeholders: dict[str, str],
) -> None:
    """Each failure of the first poll raises an exception with its translation key and placeholders."""
    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_v3_data, version=3)
    entry.add_to_hass(hass)
    coordinator = RadoffCoordinator(hass, entry)
    # The budget is 80% of the 30-second interval.
    monkeypatch.setattr(coordinator, "update_interval", timedelta(seconds=30))

    def _raise() -> Any:
        raise raised

    monkeypatch.setattr(coordinator.api, "get_devices", _raise)

    with pytest.raises(expected_type) as raised_error:
        await coordinator._async_update_data()  # noqa: SLF001

    assert type(raised_error.value) is expected_type
    assert raised_error.value.translation_domain == DOMAIN
    assert raised_error.value.translation_key == key
    assert raised_error.value.translation_placeholders == placeholders


async def test_recovery_logs_once_at_info(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first poll that succeeds after a failure writes one INFO, and the next ones none."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    requests_mock.get(
        f"{DEFAULT_BASE_URL}/data/devices", exc=requests.exceptions.ConnectionError
    )
    await _repoll(hass)

    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        await _repoll(hass)
        await _repoll(hass)

    recovered = _records(caplog, logging.INFO, logger=COORDINATOR_LOGGER)
    assert len(recovered) == 1
    assert "recovered" in recovered[0].getMessage()
    assert not _records(caplog, logging.WARNING)


async def test_timeouts_log_once(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three cycles that time out write one ERROR from the coordinator and no WARNING."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    def _too_slow() -> Any:
        raise TimeoutError

    monkeypatch.setattr(entry.runtime_data.api, "get_devices", _too_slow)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        for _ in range(3):
            await _repoll(hass)

    assert len(_records(caplog, logging.ERROR, logger=COORDINATOR_LOGGER)) == 1
    assert not _records(caplog, logging.WARNING)
    assert str(entry.runtime_data.last_exception).startswith(
        "Radoff did not answer within"
    )


async def test_a_5xx_is_a_server_error_not_an_authentication_error(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A 5xx fails the cycle with a server-error text, not an authentication one."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    register_devices(requests_mock, {"message": "Service Unavailable"}, status_code=503)
    await _repoll(hass)

    failure = entry.runtime_data.last_exception
    assert isinstance(failure, UpdateFailed)
    assert str(failure).startswith("The Radoff server reported an error")
    assert "Authentication" not in str(failure)


async def test_repeated_5xx_write_no_client_warning(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three polls answered with a 5xx write no WARNING from the API client."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    register_devices(requests_mock, {"message": "Service Unavailable"}, status_code=503)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        for _ in range(3):
            await _repoll(hass)

    assert not _records(
        caplog, logging.WARNING, logger="custom_components.radoff.api.client"
    )
    assert not _records(caplog, logging.WARNING)


async def test_the_rate_limit_message_does_not_promise_a_skip(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither the 429's exception nor the client's own line says the cycle is skipped."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        with pytest.raises(APIRateLimitError) as raised:
            await hass.async_add_executor_job(entry.runtime_data.api.get_devices)

    assert "skipping this cycle" not in str(raised.value)
    assert str(raised.value).startswith("API rate limit exceeded (HTTP 429); backing")
    client_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.radoff.api.client"
    ]
    assert client_lines
    assert not any("skipping this cycle" in line for line in client_lines)
    assert not _records(caplog, logging.WARNING)


async def test_a_series_of_429s_writes_one_warning(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three 429s in a row write one WARNING; a poll that succeeds re-arms it for the next series."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
        for _ in range(3):
            await _repoll(hass)
        assert len(_records(caplog, logging.WARNING)) == 1

        register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
        await _repoll(hass)
        register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
        await _repoll(hass)

    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 2
    assert all(w.name == COORDINATOR_LOGGER for w in warnings)
    assert "Further rate limits are logged at debug level" in warnings[0].getMessage()


async def test_a_failure_of_another_kind_does_not_end_a_series_of_429s(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cycle that fails for another reason between two 429s leaves the series open."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
        await _repoll(hass)
        register_devices(
            requests_mock, {"message": "Service Unavailable"}, status_code=503
        )
        await _repoll(hass)
        register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
        await _repoll(hass)

    assert len(_records(caplog, logging.WARNING)) == 1


async def test_a_429_on_the_first_poll_writes_no_warning(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 429 on the first poll of a setup writes no WARNING from the integration."""
    register_devices(requests_mock, RATE_LIMIT_BODY, status_code=429)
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

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not _records(caplog, logging.WARNING)


@pytest.mark.parametrize(
    "status_code",
    [HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.INTERNAL_SERVER_ERROR],
)
async def test_setup_attempts_with_a_failing_schema_write_no_warning(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    status_code: HTTPStatus,
) -> None:
    """Three setup attempts that fail on the schema write no WARNING from the integration."""
    register_devices(
        requests_mock,
        load_devices_fixture("devices_one_device.json"),
        with_schema=False,
    )
    register_measures_ranges(
        requests_mock, payloads={"nowplus": RATE_LIMIT_BODY}, status_code=status_code
    )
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

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(2):
            assert not await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _schema_requests(requests_mock, "nowplus") == 3
    assert not _records(caplog, logging.WARNING)


# ---------------------------------------------------------------------------
# Supported device types
# ---------------------------------------------------------------------------

# The devices of `devices_unsupported_type.json` a supported type leaves out.
LEFT_OUT = {"C0FFEE": "city", "CC22DD": "now", "B0BA55": "sismoff"}


async def test_a_mixed_domain_gets_only_its_nowplus_and_sense_devices(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Only the `nowplus` and the `sense` reach the device and entity registries."""
    register_devices(
        requests_mock, load_devices_fixture("devices_unsupported_type.json")
    )

    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert {device.model_id for device in devices} == {"nowplus", "sense"}
    unique_ids = {
        entity.unique_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }
    assert unique_ids
    assert not any(
        serial in unique_id for unique_id in unique_ids for serial in LEFT_OUT
    )


async def test_no_schema_is_fetched_for_a_left_out_type(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """`measures-ranges` is asked for `nowplus` and `sense` only."""
    register_devices(
        requests_mock, load_devices_fixture("devices_unsupported_type.json")
    )

    await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    asked = [
        request.qs.get("device_type")
        for request in requests_mock.request_history
        if urlsplit(request.url).path == "/analytics/measures-ranges"
    ]
    assert sorted(asked) == [["nowplus"], ["sense"]]


async def test_the_poll_keeps_the_left_out_devices_by_serial_and_type(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """The coordinator's data carries what the last poll left out, serial to type."""
    register_devices(
        requests_mock, load_devices_fixture("devices_unsupported_type.json")
    )

    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)

    assert entry.runtime_data.data.ignored_devices == LEFT_OUT


async def test_each_left_out_type_is_logged_once_without_a_serial(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two polls write one INFO per left-out type, a missing type included, and no serial."""
    payload = load_devices_fixture("devices_unsupported_type.json")
    del payload["devices"][2]["type"]
    register_devices(requests_mock, payload)

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff"):
        await _setup_entry(hass, monkeypatch, config_entry_v3_data)
        await _repoll(hass)

    above_debug = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
        and record.levelno > logging.DEBUG
        and "not supported" in record.getMessage()
    ]
    assert len(above_debug) == 3
    assert {
        next(t for t in ("'now'", "'sismoff'", "with no type") if t in message)
        for message in above_debug
    } == {"'now'", "'sismoff'", "with no type"}
    assert not any(serial in message for message in above_debug for serial in LEFT_OUT)


SENSE_PAYLOAD_SERIAL = "SNS-0000-0001"


def _nowplus_and_sense() -> dict[str, Any]:
    """Return the one-Now+ page with the synthetic Sense appended."""
    payload = load_devices_fixture("devices_one_device.json")
    payload["devices"].append(load_devices_fixture("devices_sense.json")["devices"][0])
    payload["pagination"]["total"] = len(payload["devices"])
    return payload


def _schema_requests(requests_mock: Any, device_type: str) -> int:
    return sum(
        1
        for request in requests_mock.request_history
        if urlsplit(request.url).path == "/analytics/measures-ranges"
        and request.qs.get("device_type") == [device_type]
    )


def _schema_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.radoff")
        and record.levelno == logging.WARNING
        and "could not fetch the measurement schema" in record.getMessage()
    ]


async def test_load_schemas_asks_for_the_types_of_the_given_devices(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Given devices, the schema load asks for their types and skips those loaded."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    coordinator = entry.runtime_data

    await coordinator.async_load_schemas(
        [
            RadoffDevice(serial_number="SNS-1", device_type="sense", name="S"),
            RadoffDevice(serial_number="SER-1", device_type="nowplus", name="N"),
        ]
    )

    assert _schema_requests(requests_mock, "sense") == 1
    assert _schema_requests(requests_mock, "nowplus") == 1
    assert "sense" in coordinator.schemas


async def test_ready_devices_leave_out_a_type_without_schema(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A polled device whose type has no schema yet is in the data but not ready."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    register_devices(requests_mock, _nowplus_and_sense(), with_schema=False)
    register_measures_ranges(
        requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
    )

    await _repoll(hass)

    coordinator = entry.runtime_data
    assert {d.serial_number for d in coordinator.data.devices} == {
        "SER-0000-0001",
        SENSE_PAYLOAD_SERIAL,
    }
    assert [d.serial_number for d in coordinator.ready_devices()] == ["SER-0000-0001"]


async def test_a_rate_limited_schema_does_not_skip_the_cycle(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 429 on a new type's schema keeps the poll's data and writes the schema WARNING."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    register_devices(requests_mock, _nowplus_and_sense(), with_schema=False)
    register_measures_ranges(
        requests_mock,
        payloads={"sense": RATE_LIMIT_BODY},
        status_code=HTTPStatus.TOO_MANY_REQUESTS,
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff"):
        await _repoll(hass)

    coordinator = entry.runtime_data
    assert coordinator.last_update_success
    assert SENSE_PAYLOAD_SERIAL in {d.serial_number for d in coordinator.data.devices}
    assert coordinator._rate_limit_delay is None  # noqa: SLF001
    assert len(_schema_warnings(caplog)) == 1


async def test_an_auth_error_on_a_new_type_schema_waits_like_any_failure(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Credentials refused on a new type's schema write the WARNING and start no re-auth."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    register_devices(requests_mock, _nowplus_and_sense(), with_schema=False)

    def _refused(device_type: str) -> Any:
        raise AuthInvalidError(device_type)

    monkeypatch.setattr(entry.runtime_data.api, "get_measures_ranges", _refused)

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff"):
        await _repoll(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.last_update_success
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(_schema_warnings(caplog)) == 1


async def test_a_loaded_schema_ends_the_warning_series(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a schema loads, the next failing type writes its own WARNING."""
    register_devices(requests_mock, load_devices_fixture("devices_one_device.json"))
    entry = await _setup_entry(hass, monkeypatch, config_entry_v3_data)
    coordinator = entry.runtime_data
    sense = [RadoffDevice(serial_number="SNS-1", device_type="sense", name="S")]
    other = [RadoffDevice(serial_number="OTH-1", device_type="city", name="C")]

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff"):
        register_measures_ranges(
            requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
        )
        await coordinator._async_load_schemas_at_runtime(sense)  # noqa: SLF001
        await coordinator._async_load_schemas_at_runtime(sense)  # noqa: SLF001
        assert len(_schema_warnings(caplog)) == 1

        register_measures_ranges(requests_mock)
        await coordinator._async_load_schemas_at_runtime(sense)  # noqa: SLF001
        register_measures_ranges(
            requests_mock, status_code=HTTPStatus.INTERNAL_SERVER_ERROR
        )
        await coordinator._async_load_schemas_at_runtime(other)  # noqa: SLF001

    assert "sense" in coordinator.schemas
    assert len(_schema_warnings(caplog)) == 2
