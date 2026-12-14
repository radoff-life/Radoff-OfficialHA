"""
The device call and the data model it builds, against payloads shaped like the API's.

Covers: telemetry to readings, the serial as identity, `telemetry: null`,
the type filter, the pagination loop and its guards, the nested LIFE.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest
import requests

from custom_components.radoff.api import API
from custom_components.radoff.api.client import MAX_DEVICE_PAGES

from .conftest import (
    BASE_URL,
    auth_result,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
)

DOMAIN_PREFIX = "test-domain-1"

# The device of `devices_page.json` that reports: a `nowplus`,
# `connection_status: connected`, with a full telemetry block. Its companion
# in the same fixture is a `sense` with `telemetry: null`, which is the
# other half of what these tests need.
REPORTING_SERIAL = "A1B2C3"
SILENT_SERIAL = "D4E5F6"

# The 9 measurements `telemetry` carries on that device - i.e. its keys
# minus the two that are not measurements (`timestamp`, `device_type`).
EXPECTED_FIELDS = {
    "aqi_value",
    "eco2",
    "internal_temperature",
    "pm1",
    "pm10",
    "pm25",
    "pressure",
    "relative_humidity",
    "tvoc",
}


def _api(monkeypatch: pytest.MonkeyPatch) -> API:
    """Return an authenticated client whose Cognito handshake is mocked away."""
    patch_authenticate_user(
        monkeypatch, result=auth_result(make_id_token([DOMAIN_PREFIX]))
    )
    return API(
        username="user@example.com",
        password="hunter2",
        domain_prefix=DOMAIN_PREFIX,
    )


def _real_page() -> dict[str, Any]:
    """A mutable copy of the one-page device list in `devices_page.json`."""
    return copy.deepcopy(load_fixture("devices_page.json"))


def _devices_of(page: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index a page's raw devices by serial, for readable mutation in tests."""
    return {device["serial_number"]: device for device in page["devices"]}


# ---------------------------------------------------------------------------
# The flat telemetry block
# ---------------------------------------------------------------------------


def test_telemetry_becomes_readings_keyed_by_field_name(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Every measurement of `telemetry` is one reading, keyed by its field name."""
    register_devices(requests_mock, _real_page())

    devices = _api(monkeypatch).get_devices()

    # Both devices of the page: one `nowplus`, one `sense`.
    assert len(devices) == 2
    device = next(d for d in devices if d.serial_number == REPORTING_SERIAL)
    assert set(device.readings) == EXPECTED_FIELDS
    assert device.readings["internal_temperature"].value == 21.4375
    assert device.readings["pressure"].value == 101210.0
    # Every reading knows its own name, and it is the key it is filed under.
    assert all(field == reading.name for field, reading in device.readings.items())


def test_the_serial_is_the_identity_and_the_new_fields_are_carried(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """`serial_number` identifies the device, and the 2.0-only fields reach the model."""
    register_devices(requests_mock, _real_page())

    device = _api(monkeypatch).get_devices()[0]

    assert device.serial_number == REPORTING_SERIAL
    assert device.device_type == "nowplus"
    assert device.connection_status == "connected"
    assert device.connection_status_updated_at is not None
    assert device.firmware_version == "0.3.1"
    assert device.domain_prefix == "test-domain-1"
    assert device.room_name and device.building_name
    # Both halves of each pair: the label a person wrote and the stable
    # slug that survives a rename.
    assert device.room_slug == "test-domain-1-flat_living"
    assert device.building_slug == "test-domain-1-flat"
    assert device.stale is False


def test_every_reading_carries_the_blocks_own_timestamp(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """`measured_at` is the block's timestamp, identical on every reading."""
    register_devices(requests_mock, _real_page())

    device = _api(monkeypatch).get_devices()[0]

    measured_at = {reading.measured_at for reading in device.readings.values()}
    assert len(measured_at) == 1
    assert measured_at.pop() == device.telemetry_timestamp
    assert device.telemetry_timestamp is not None
    assert device.telemetry_timestamp.tzinfo is not None


def test_telemetry_null_is_no_data_and_not_an_error(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A device with `telemetry: null` is `stale=True` and raises nothing."""
    register_devices(requests_mock, _real_page())

    devices = _api(monkeypatch).get_devices()
    silent = next(d for d in devices if d.serial_number == SILENT_SERIAL)

    assert silent.stale is True
    assert silent.readings == {}
    assert silent.telemetry_timestamp is None
    # The identity fields still arrive: a silent device is still a device.
    assert silent.device_type == "sense"


def test_both_supported_types_are_kept(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A `nowplus` and a `sense` on the same page both survive the type filter."""
    register_devices(requests_mock, _real_page())

    devices = _api(monkeypatch).get_devices()
    serials = {device.serial_number for device in devices}

    assert serials == {REPORTING_SERIAL, SILENT_SERIAL}
    assert {device.device_type for device in devices} == {"nowplus", "sense"}


def test_a_device_with_no_type_is_left_out(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A missing `type` is no supported type: the device is left out and noted."""
    page = _real_page()
    del _devices_of(page)[REPORTING_SERIAL]["type"]
    register_devices(requests_mock, page)

    api = _api(monkeypatch)
    devices = api.get_devices()

    assert [device.serial_number for device in devices] == [SILENT_SERIAL]
    assert api.ignored_devices == {REPORTING_SERIAL: ""}


def test_every_unsupported_type_is_left_out_and_noted(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Only `nowplus` and `sense` become devices; the rest are noted by serial and type."""
    register_devices(requests_mock, load_fixture("devices_unsupported_type.json"))

    api = _api(monkeypatch)
    devices = api.get_devices()

    assert {device.device_type for device in devices} == {"nowplus", "sense"}
    assert api.ignored_devices == {
        "C0FFEE": "city",
        "CC22DD": "now",
        "B0BA55": "sismoff",
    }


def test_the_left_out_devices_are_those_of_the_last_call(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A second call replaces what the first one left out instead of adding to it."""
    api = _api(monkeypatch)

    register_devices(requests_mock, load_fixture("devices_unsupported_type.json"))
    api.get_devices()
    register_devices(requests_mock, _real_page())
    api.get_devices()

    assert api.ignored_devices == {}


def test_a_failed_page_keeps_the_previous_left_out_devices(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A walk that fails on page 2 leaves the previous call's set whole, not half-built."""
    api = _api(monkeypatch)
    register_devices(requests_mock, load_fixture("devices_unsupported_type.json"))
    api.get_devices()

    first, _ = _two_pages()
    _devices_of(first)[SILENT_SERIAL]["type"] = "sismoff"
    requests_mock.get(
        f"{BASE_URL}/data/devices",
        [
            {"json": first, "status_code": 200},
            {"exc": requests.exceptions.ConnectionError},
        ],
    )
    with pytest.raises(requests.exceptions.ConnectionError):
        api.get_devices()

    assert api.ignored_devices == {
        "C0FFEE": "city",
        "CC22DD": "now",
        "B0BA55": "sismoff",
    }


def test_a_left_out_device_logs_nothing_above_debug(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither an unknown status nor a missing serial on an unsupported device reaches WARNING."""
    page = load_fixture("devices_unsupported_type.json")
    devices = _devices_of(page)
    devices["B0BA55"]["connection_status"] = "rebooting"
    del devices["CC22DD"]["serial_number"]
    register_devices(requests_mock, page)

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.api.client"):
        _api(monkeypatch).get_devices()

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.radoff.api.client"
        and record.levelno > logging.DEBUG
    ] == []


def test_non_measurement_telemetry_keys_never_become_readings(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """`timestamp`, `device_type` and any non-numeric field become no reading."""
    page = _real_page()
    _devices_of(page)[REPORTING_SERIAL]["telemetry"]["radon_status"] = "ok"
    register_devices(requests_mock, page)

    readings = _api(monkeypatch).get_devices()[0].readings

    assert "timestamp" not in readings
    assert "device_type" not in readings
    assert "radon_status" not in readings
    assert set(readings) == EXPECTED_FIELDS


def test_fields_are_read_by_name_and_never_by_position(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Reversing the order of the payload's keys changes nothing."""
    ordered = _real_page()
    reversed_page = _real_page()
    telemetry = _devices_of(reversed_page)[REPORTING_SERIAL]["telemetry"]
    _devices_of(reversed_page)[REPORTING_SERIAL]["telemetry"] = dict(
        reversed(list(telemetry.items()))
    )

    register_devices(requests_mock, ordered)
    from_ordered = _api(monkeypatch).get_devices()[0].readings

    register_devices(requests_mock, reversed_page)
    from_reversed = _api(monkeypatch).get_devices()[0].readings

    assert {field: reading.value for field, reading in from_ordered.items()} == {
        field: reading.value for field, reading in from_reversed.items()
    }


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


def _two_pages() -> tuple[dict[str, Any], dict[str, Any]]:
    """Two pages built from the fixture's device object, with the API's `pagination` shape."""
    first = _real_page()
    first["pagination"] = {"page": 1, "page_size": 2, "total": 3, "total_pages": 2}

    second = _real_page()
    second_devices = _devices_of(second)
    second_devices[REPORTING_SERIAL]["serial_number"] = "A1B2C4"
    second["devices"] = [second_devices[REPORTING_SERIAL]]
    second["pagination"] = {"page": 2, "page_size": 2, "total": 3, "total_pages": 2}

    return first, second


def test_the_loop_follows_total_pages(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A device on page 2 is collected: the client does not stop at page 1."""
    register_devices(requests_mock, *_two_pages())

    devices = _api(monkeypatch).get_devices()

    assert {device.serial_number for device in devices} == {
        REPORTING_SERIAL,
        SILENT_SERIAL,
        "A1B2C4",
    }
    assert [request.qs["page"] for request in requests_mock.request_history] == [
        ["1"],
        ["2"],
    ]


def test_one_page_costs_exactly_one_request(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A single-page response ends the loop, and the whole cycle is one call."""
    register_devices(requests_mock, _real_page())

    _api(monkeypatch).get_devices()

    assert len(requests_mock.request_history) == 1
    assert requests_mock.request_history[0].qs["page_size"] == ["200"]


def test_a_serial_repeated_across_pages_is_collected_once(
    monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A serial seen twice while walking the pages produces one device, not two."""
    first, second = _two_pages()
    _devices_of(second)["A1B2C4"]["serial_number"] = REPORTING_SERIAL

    register_devices(requests_mock, first, second)
    devices = _api(monkeypatch).get_devices()

    assert [device.serial_number for device in devices] == [
        REPORTING_SERIAL,
        SILENT_SERIAL,
    ]


def test_a_never_ending_pagination_stops_at_the_ceiling(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A `total_pages` that never terminates costs a bounded cycle, not a hang."""
    endless = _real_page()
    endless["pagination"] = {
        "page": 1,
        "page_size": 200,
        "total": 10_000,
        "total_pages": 9_999,
    }
    register_devices(requests_mock, endless)

    with caplog.at_level(logging.WARNING, logger="custom_components.radoff.api.client"):
        devices = _api(monkeypatch).get_devices()

    assert len(requests_mock.request_history) == MAX_DEVICE_PAGES
    # The same two devices over and over, deduplicated by serial.
    assert len(devices) == 2
    assert "ceiling" in caplog.text


# ---------------------------------------------------------------------------
# The nested LIFE
# ---------------------------------------------------------------------------


def test_a_nested_life_is_logged_and_produces_no_device(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A nested LIFE produces no device of its own, and one DEBUG line names it."""
    page = _real_page()
    controller = copy.deepcopy(_devices_of(page)[REPORTING_SERIAL])
    slave = copy.deepcopy(_devices_of(page)[SILENT_SERIAL])

    slave["serial_number"] = "B1C2D3"
    slave["type"] = "life"
    slave["domain_prefix"] = "test-domain-2"
    slave["managed_by_device_serial"] = "E1F2A3"

    controller["serial_number"] = "E1F2A3"
    controller["type"] = "city"
    controller["controller_of_device_serial"] = "B1C2D3"
    controller["controller_of_device"] = slave

    page["devices"] = [*page["devices"], controller]
    register_devices(requests_mock, page)

    api = _api(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.api.client"):
        devices = api.get_devices()

    # The `city` controller is left out for its type like any other; the
    # nested LIFE is not even that, only reported.
    assert {device.serial_number for device in devices} == {
        REPORTING_SERIAL,
        SILENT_SERIAL,
    }
    assert api.ignored_devices == {"E1F2A3": "city"}
    naming_the_nested = [
        record for record in caplog.records if "does not model" in record.getMessage()
    ]
    assert len(naming_the_nested) == 1
    assert naming_the_nested[0].levelno == logging.DEBUG
    # Both serials of the line are cut to their last four characters.
    message = naming_the_nested[0].getMessage()
    assert "...F2A3" in message
    assert "...C2D3" in message
    assert "E1F2A3" not in message
    assert "B1C2D3" not in message


# ---------------------------------------------------------------------------
# The serial in the DEBUG lines of the parse
# ---------------------------------------------------------------------------


def _debug_lines_of_the_client(
    caplog: pytest.LogCaptureFixture, text: str
) -> list[str]:
    """Return the DEBUG messages of the client that carry `text`."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.radoff.api.client"
        and record.levelno == logging.DEBUG
        and text in record.getMessage()
    ]


def test_the_line_on_ignored_telemetry_fields_names_the_device_by_its_last_four(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on non-numeric telemetry fields carries the serial's last four characters only."""
    page = _real_page()
    _devices_of(page)[REPORTING_SERIAL]["telemetry"]["radon_status"] = "ok"
    register_devices(requests_mock, page)

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.api.client"):
        _api(monkeypatch).get_devices()

    (line,) = _debug_lines_of_the_client(caplog, "non-numeric")
    assert "...B2C3" in line
    assert REPORTING_SERIAL not in line


def test_the_line_on_a_device_without_telemetry_names_it_by_its_last_four(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on a device that carries no telemetry has the serial's last four characters only."""
    register_devices(requests_mock, _real_page())

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.api.client"):
        _api(monkeypatch).get_devices()

    (line,) = _debug_lines_of_the_client(caplog, "no telemetry")
    assert "...E5F6" in line
    assert SILENT_SERIAL not in line


def test_the_line_on_a_device_without_connection_status_names_it_by_its_last_four(
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DEBUG line on a device that carries no connection status has the serial's last four characters only."""
    page = _real_page()
    _devices_of(page)[REPORTING_SERIAL]["connection_status"] = None
    register_devices(requests_mock, page)

    with caplog.at_level(logging.DEBUG, logger="custom_components.radoff.api.client"):
        _api(monkeypatch).get_devices()

    (line,) = _debug_lines_of_the_client(caplog, "no connection_status")
    assert "...B2C3" in line
    assert REPORTING_SERIAL not in line
