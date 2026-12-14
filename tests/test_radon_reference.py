"""
The reference level each Sense is held to and the indicative verdict on its
annual radon average, with the two entities that carry them.

Covers: default, chosen, refused and restored levels, the verdict and its
720 hours, availability, devices without radon.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import requests
from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import mock_restore_cache
from sqlalchemy.exc import OperationalError

from custom_components.radoff import coordinator as coordinator_module
from custom_components.radoff.const import DOMAIN

from .conftest import BASE_URL, load_devices_fixture, register_devices
from .test_radon_stats import (
    RADON_ENTITY_ID,
    SENSE_SERIAL,
    _import_hours,
    _poll,
    _setup,
)

if TYPE_CHECKING:
    from homeassistant.components.recorder import Recorder
    from homeassistant.core import HomeAssistant

LEVEL_ENTITY_ID = "select.bedroom_radon_reference_level"
ABOVE_ENTITY_ID = "binary_sensor.bedroom_radon_above_reference_level_indicative"


def _hours(count: int, mean: float) -> dict[timedelta, tuple[float, float]]:
    """`count` consecutive hourly rows, each with `mean` as mean and maximum."""
    return {timedelta(hours=h): (mean, mean) for h in range(1, count + 1)}


def _state(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def _set_level(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": LEVEL_ENTITY_ID, "option": option},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_reference_level_defaults_to_300(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense's reference level is a config select of 100, 200 and 300, set to 300."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    state = _state(hass, LEVEL_ENTITY_ID)
    assert state.state == "300"
    assert state.attributes["options"] == ["100", "200", "300"]
    registry = er.async_get(hass)
    level = registry.async_get(LEVEL_ENTITY_ID)
    assert level is not None
    assert level.unique_id == f"{DOMAIN}-{SENSE_SERIAL}-radon_reference_level"
    assert level.translation_key == "radon_reference_level"
    assert level.entity_category is er.EntityCategory.CONFIG
    assert level.device_id == registry.async_get(RADON_ENTITY_ID).device_id
    assert entry.runtime_data.radon_stats.reference_levels == {SENSE_SERIAL: 300}


async def test_reference_level_accepts_200(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Choosing 200 shows on the entity and holds the Sense to it."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    await _set_level(hass, "200")

    assert _state(hass, LEVEL_ENTITY_ID).state == "200"
    assert entry.runtime_data.radon_stats.reference_levels == {SENSE_SERIAL: 200}


async def test_reference_level_rejects_150(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A level that is not one of the options is refused and changes nothing."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    with pytest.raises(ServiceValidationError):
        await _set_level(hass, "150")

    assert _state(hass, LEVEL_ENTITY_ID).state == "300"
    assert entry.runtime_data.radon_stats.reference_levels == {SENSE_SERIAL: 300}


def _restore_level(hass: HomeAssistant, option: str) -> None:
    """Leave `option` as the reference level saved before a restart."""
    mock_restore_cache(hass, (State(LEVEL_ENTITY_ID, option),))


async def test_reference_level_is_restored_after_restart(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A level saved before a restart comes back and the first verdict uses it."""
    _restore_level(hass, "200")
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 250.0))

    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    assert _state(hass, LEVEL_ENTITY_ID).state == "200"
    assert entry.runtime_data.radon_stats.reference_levels == {SENSE_SERIAL: 200}
    above = _state(hass, ABOVE_ENTITY_ID)
    assert above.state == "on"
    assert above.attributes["reference_level"] == 200


async def test_a_restored_level_outside_the_options_falls_back_to_300(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A saved level that is not 100, 200 or 300 is dropped for the default 300."""
    _restore_level(hass, "150")

    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    assert _state(hass, LEVEL_ENTITY_ID).state == "300"
    assert entry.runtime_data.radon_stats.reference_levels == {SENSE_SERIAL: 300}


async def test_sense_gets_an_above_reference_problem_sensor(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense gets a problem binary sensor for its verdict, on the radon device."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    registry = er.async_get(hass)
    above = registry.async_get(ABOVE_ENTITY_ID)
    assert above is not None
    assert above.unique_id == f"{DOMAIN}-{SENSE_SERIAL}-radon_above_reference"
    assert above.translation_key == "radon_above_reference"
    assert above.original_device_class == "problem"
    assert above.device_id == registry.async_get(RADON_ENTITY_ID).device_id


async def test_above_reference_is_unknown_before_720_hours(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """With 719 hours of data the verdict is unknown, whatever the average, and names its level."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(719, 900.0))

    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()

    above = _state(hass, ABOVE_ENTITY_ID)
    assert above.state == "unknown"
    assert above.attributes["reference_level"] == 300


async def test_above_reference_is_unknown_without_statistics(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """Without the recorder the verdict is unknown and still names its level."""
    await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)

    above = _state(hass, ABOVE_ENTITY_ID)
    assert above.state == "unknown"
    assert above.attributes["reference_level"] == 300


async def test_above_reference_turns_on_over_the_level(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """An annual average of 250 over 720 hours is above 200 and not above 300."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 250.0))
    await entry.runtime_data.radon_stats.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, ABOVE_ENTITY_ID).state == "off"

    await _set_level(hass, "200")
    above = _state(hass, ABOVE_ENTITY_ID)
    assert above.state == "on"
    assert above.attributes["reference_level"] == 200

    await _set_level(hass, "300")
    above = _state(hass, ABOVE_ENTITY_ID)
    assert above.state == "off"
    assert above.attributes["reference_level"] == 300


async def test_both_stay_available_while_the_sense_is_disconnected(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A disconnected Sense keeps its level and its verdict available, as they were."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 250.0))
    await _set_level(hass, "200")
    await _poll(hass, entry)
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"

    payload = load_devices_fixture("devices_sense.json")
    payload["devices"][0]["connection_status"] = "disconnected"
    register_devices(requests_mock, payload)
    await _poll(hass, entry)

    assert _state(hass, RADON_ENTITY_ID).state == "unavailable"
    assert _state(hass, LEVEL_ENTITY_ID).state == "200"
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"


async def test_both_stay_available_while_the_api_is_down(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A failed poll leaves the level and the verdict available, as they were."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 250.0))
    await _set_level(hass, "200")
    await _poll(hass, entry)
    requests_mock.get(
        f"{BASE_URL}/data/devices", exc=requests.exceptions.ConnectionError
    )

    await _poll(hass, entry)

    assert not entry.runtime_data.last_update_success
    assert _state(hass, LEVEL_ENTITY_ID).state == "200"
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"


async def test_above_reference_is_unknown_while_the_sense_is_out_of_the_poll(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A Sense left out of a poll has an unknown verdict, back to its verdict once listed again."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 250.0))
    await _set_level(hass, "200")
    await _poll(hass, entry)
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"

    payload = load_devices_fixture("devices_sense.json")
    payload["devices"] = []
    register_devices(requests_mock, payload)
    await _poll(hass, entry)
    assert _state(hass, ABOVE_ENTITY_ID).state == "unknown"

    register_devices(requests_mock, load_devices_fixture("devices_sense.json"))
    await _poll(hass, entry)
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"


async def test_above_reference_is_unavailable_while_the_database_fails(
    recorder_mock: Recorder,  # noqa: ARG001
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A failed statistics read takes the verdict down, not the level, until it recovers."""
    entry = await _setup(hass, monkeypatch, requests_mock, config_entry_v3_data)
    await _import_hours(hass, RADON_ENTITY_ID, _hours(720, 450.0))
    radon_stats = entry.runtime_data.radon_stats
    failure = OperationalError("SELECT", {}, Exception("database is locked"))

    with patch.object(
        coordinator_module, "statistics_during_period", side_effect=failure
    ):
        await radon_stats.async_refresh()
        await hass.async_block_till_done()
    assert _state(hass, ABOVE_ENTITY_ID).state == "unavailable"
    assert _state(hass, LEVEL_ENTITY_ID).state == "300"

    await radon_stats.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, ABOVE_ENTITY_ID).state == "on"


async def test_now_plus_gets_neither_entity(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    config_entry_v3_data: dict[str, Any],
) -> None:
    """A device whose schema has no radon gets no reference level and no verdict."""
    await _setup(
        hass,
        monkeypatch,
        requests_mock,
        config_entry_v3_data,
        "devices_one_device.json",
    )

    keys = {
        entry.unique_id.rsplit("-", 1)[-1]
        for entry in er.async_get(hass).entities.values()
    }
    assert keys
    assert "radon_reference_level" not in keys
    assert "radon_above_reference" not in keys
