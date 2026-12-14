"""
Bait values on the three paths that produce log records, and on the dump.

Covers: the levels every declared field may be written at, the HTTP library's
warnings, the scrubbing of text the integration did not write, and the dump.
"""

from __future__ import annotations

import copy
import json
import logging
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
from pytest_homeassistant.common import MockConfigEntry
from requests.adapters import HTTPAdapter
from urllib3.exceptions import HeaderParsingError
from urllib3.util import Retry

from custom_components.radoff import (
    _LEGACY_SLUG_TO_MEASURE,
    _parse_legacy_unique_id,
    async_migrate_entry,
)
from custom_components.radoff.api import PublicAPI, installation_id
from custom_components.radoff.const import (
    AUTH_MODE_API_KEY,
    CONF_AUTH_MODE,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    PERSONAL,
    SECRETS,
    TENANT,
)
from custom_components.radoff.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)
from custom_components.radoff.redact import REDACTED, short_serial

from .conftest import (
    BASE_URL,
    PUBLIC_URL,
    auth_result,
    load_devices_fixture,
    load_fixture,
    make_id_token,
    patch_authenticate_user,
    register_devices,
    register_domains,
    register_mint,
    register_revoke,
)

# One bait value per declared field, recognisable on sight in a log or a
# dump, and shaped like the real thing where the shape is what the code
# reads: a legacy identifier is a UUID, a username is an email address.
CANARY_PASSWORD = "RDF-CANARY-PASSWORD-0001"
CANARY_ACCESS_TOKEN = "RDF-CANARY-ACCESS-0001"
CANARY_REFRESH_TOKEN = "RDF-CANARY-REFRESH-0001"
CANARY_USERNAME = "canary.user@canary.invalid"
CANARY_DOMAIN_PREFIX = "canary-tenant"
CANARY_DOMAIN_ID = "ca9a1c00-0000-4000-8000-000000000001"
CANARY_LEGACY_DEVICE_ID = "ca9a1c00-0000-4000-8000-000000000002"
CANARY_SERIAL = "RDF-CANARY-0001"
CANARY_NESTED_SERIAL = "RDF-CANARY-0002"
CANARY_LEFT_OUT_SERIAL = "RDF-CANARY-0003"

# Where a device stands: the area its card gets, never a log line.
CANARY_ROOM = "RDF-CANARY-ROOM-0001"
CANARY_BUILDING = "RDF-CANARY-BUILDING-0001"

CANARY_SUB = "ca9a1c00-0000-4000-8000-00000000005b"
CANARY_ID_TOKEN = make_id_token([CANARY_DOMAIN_ID], sub=CANARY_SUB)

# The shape of a real key, `rdf_<key_id>_<secret>`, recognisable on sight.
CANARY_API_KEY = "rdf_ca9a1c0000004000800000000000000a_RDF-CANARY-API-KEY-SECRET-0001"

# What the mint request carries for the canary account on any instance: the
# instance id is the test's own, so the value is computed once it is known.
CANARY_INSTANCE_ID = "ca9a1c00-0000-4000-8000-00000000001d"
CANARY_INSTALLATION_ID = installation_id(CANARY_INSTANCE_ID, CANARY_SUB)

SECRET_VALUES = frozenset(
    {
        CANARY_PASSWORD,
        CANARY_ID_TOKEN,
        CANARY_ACCESS_TOKEN,
        CANARY_REFRESH_TOKEN,
        CANARY_API_KEY,
    }
)
PERSONAL_VALUES = frozenset({CANARY_USERNAME, CANARY_SUB, CANARY_INSTALLATION_ID})
TENANT_VALUES = frozenset(
    {
        CANARY_DOMAIN_PREFIX,
        CANARY_DOMAIN_ID,
        CANARY_LEGACY_DEVICE_ID,
        CANARY_SERIAL,
        CANARY_NESTED_SERIAL,
        CANARY_LEFT_OUT_SERIAL,
    }
)

CANARY_ENTRY_DATA = {
    "username": CANARY_USERNAME,
    "password": CANARY_PASSWORD,
    "domain_prefix": CANARY_DOMAIN_PREFIX,
}

# Everything a record is made of, the traceback included: what reaches
# `home-assistant.log` is the formatted record, not the format string.
_FORMATTER = logging.Formatter("%(message)s")

# Records of this integration. Code this repository does not own - Home
# Assistant, the HTTP library - is held to the credentials rule and, above
# DEBUG, to the tenant rule: the domain travels in every request's URL.
_OURS = f"custom_components.{DOMAIN}"


def records_of(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return every record of one test, the ones its fixtures emitted included."""
    return [*caplog.get_records("setup"), *caplog.records]


def _rendered(record: logging.LogRecord) -> str:
    """Return one record as the log file would hold it."""
    return _FORMATTER.format(record)


def _leak(record: logging.LogRecord, value: str) -> str:
    """Return the failure text naming the value, the level and the line."""
    return (
        f"{record.levelname} record from {record.name}:{record.lineno} "
        f"carries {value!r}: {_rendered(record)}"
    )


def assert_log_holds_the_line(records: list[logging.LogRecord]) -> None:
    """Assert no bait value reached a record it is not allowed at."""
    for record in records:
        text = _rendered(record)

        for value in SECRET_VALUES:
            assert value not in text, _leak(record, value)

        if record.levelno > logging.DEBUG:
            for value in TENANT_VALUES:
                assert value not in text, _leak(record, value)

        if not record.name.startswith(_OURS):
            continue

        # Personal data is held at every level, `DEBUG` included.
        for value in PERSONAL_VALUES:
            assert value not in text, _leak(record, value)


def assert_dump_holds_the_line(diagnostics: dict[str, Any]) -> None:
    """Assert no bait value survived anywhere in a diagnostics dump."""
    dumped = json.dumps(diagnostics, default=str)
    for value in SECRET_VALUES | PERSONAL_VALUES | TENANT_VALUES:
        assert value not in dumped, f"the diagnostics dump carries {value!r}"


def canary_devices_page() -> dict[str, Any]:
    """Return a one-device page carrying bait values in every identifying field."""
    page = load_devices_fixture("devices_one_device.json")
    device = page["devices"][0]
    device["serial_number"] = CANARY_SERIAL
    device["domain_prefix"] = CANARY_DOMAIN_PREFIX

    # A status outside the taxonomy and a device model this version does not
    # know: the two points that report a device by name at all.
    device["connection_status"] = "canary-unknown-status"

    # A device of a type this integration leaves out, with a status of its
    # own: deduplication is by value, so sharing one would hide its warning.
    left_out = copy.deepcopy(device)
    left_out["serial_number"] = CANARY_LEFT_OUT_SERIAL
    left_out["type"] = "sismoff"
    left_out["connection_status"] = "canary-left-out-status"

    nested = copy.deepcopy(device)
    nested["serial_number"] = CANARY_NESTED_SERIAL
    nested["type"] = "life"
    nested["managed_by_device_serial"] = CANARY_SERIAL
    device["controller_of_device_serial"] = CANARY_NESTED_SERIAL
    device["controller_of_device"] = nested

    page["devices"].append(left_out)
    page["pagination"]["total"] = len(page["devices"])
    return page


def placed_devices_page() -> dict[str, Any]:
    """Return the bait page with every device, the nested one too, in the bait room and building."""
    page = canary_devices_page()
    placed = [*page["devices"], page["devices"][0]["controller_of_device"]]
    for device in placed:
        device["room_name"] = CANARY_ROOM
        device["building_name"] = CANARY_BUILDING
    return page


async def set_up_poll_reload_poll(
    hass: HomeAssistant, requests_mock: Any
) -> MockConfigEntry:
    """Set up the placed bait page, poll, reload with the entities already registered, poll."""
    register_devices(requests_mock, placed_devices_page())

    entry = canary_config_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    return entry


def canary_domains_payload() -> dict[str, Any]:
    """Return a discovery payload with the bait domain and a malformed entry."""
    payload = load_fixture("domains_multi.json")
    payload["email"] = CANARY_USERNAME
    payload["domains"][0]["domain"]["prefix"] = CANARY_DOMAIN_PREFIX
    payload["domains"][0]["domain"]["name"] = "Canary"

    # An element the flow cannot use, which is exactly the one whose contents
    # are unknown: it must be reported by its keys.
    payload["domains"].append(
        {
            "domain": {"id": CANARY_DOMAIN_ID, "password": CANARY_PASSWORD},
            "role": {"code": "user"},
        }
    )
    return payload


def canary_config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry of the current version, carrying bait values."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=CANARY_ENTRY_DATA,
        options={"generate_index": True},
        version=3,
        unique_id=CANARY_USERNAME,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def canary_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the Cognito handshake with bait tokens."""
    patch_authenticate_user(
        monkeypatch,
        result=auth_result(
            CANARY_ID_TOKEN,
            access_token=CANARY_ACCESS_TOKEN,
            refresh_token=CANARY_REFRESH_TOKEN,
        ),
    )


@pytest.fixture
async def canary_entry(
    hass: HomeAssistant,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> MockConfigEntry:
    """Set up one entry against a device page full of bait values."""
    register_devices(requests_mock, canary_devices_page())

    entry = canary_config_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.parametrize("serial", [None, "", "ABCD"])
def test_a_serial_with_nothing_to_drop_is_held_back_whole(serial: str | None) -> None:
    """A missing serial, or one no longer than the shown tail, logs as the redaction marker."""
    assert short_serial(serial) == REDACTED


def test_a_longer_serial_logs_as_its_last_four_characters() -> None:
    """A serial longer than four characters logs as its last four only."""
    assert short_serial("SN0001ABCD") == "...ABCD"


async def test_a_poll_writes_no_identifier_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """A full poll writes no credential at any level and no identifier above DEBUG."""
    caplog.set_level(logging.DEBUG)
    register_devices(requests_mock, canary_devices_page())

    entry = canary_config_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert_log_holds_the_line(records_of(caplog))


async def test_room_and_building_are_written_at_no_level(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """A setup that gives a device its area, and the poll after it, write neither room nor building, DEBUG included."""
    caplog.set_level(logging.DEBUG)
    register_devices(requests_mock, placed_devices_page())

    entry = canary_config_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, CANARY_SERIAL), entry.entry_id
    )
    assert device is not None
    assert device.area_id is not None
    area = ar.async_get(hass).async_get_area(device.area_id)
    assert area is not None
    assert area.name == CANARY_ROOM
    for record in records_of(caplog):
        if not record.name.startswith(_OURS):
            continue
        text = _rendered(record)
        for value in (CANARY_ROOM, CANARY_BUILDING):
            assert value not in text, _leak(record, value)


async def test_a_reload_writes_the_area_slug_of_no_entity_at_any_level(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """A reload with the entities registered writes neither room nor building, nor the room's slug, at any level."""
    caplog.set_level(logging.DEBUG)

    entry = await set_up_poll_reload_poll(hass, requests_mock)

    registered = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    room_slug = slugify(CANARY_ROOM)
    assert any(room_slug in item.entity_id for item in registered)
    assert any(
        (parsed := _parse_legacy_unique_id(item.unique_id)) is not None
        and parsed[0] not in _LEGACY_SLUG_TO_MEASURE
        for item in registered
    )
    for record in records_of(caplog):
        if not record.name.startswith(_OURS):
            continue
        text = _rendered(record)
        for value in (
            CANARY_ROOM,
            CANARY_BUILDING,
            room_slug,
            slugify(CANARY_BUILDING),
        ):
            assert value not in text, _leak(record, value)


async def test_a_poll_after_a_reload_writes_no_whole_serial_at_any_level(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """A setup, a poll, a reload and a poll write no device serial whole, DEBUG included."""
    caplog.set_level(logging.DEBUG)

    await set_up_poll_reload_poll(hass, requests_mock)

    for record in records_of(caplog):
        if not record.name.startswith(_OURS):
            continue
        text = _rendered(record)
        for value in (CANARY_SERIAL, CANARY_NESTED_SERIAL, CANARY_LEFT_OUT_SERIAL):
            assert value not in text, _leak(record, value)


async def test_a_failed_request_writes_no_identifier_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """A network failure holds its request URL above DEBUG, traceback included."""
    caplog.set_level(logging.DEBUG)

    # The message a failed request carries is the library's, and quotes the
    # URL whole: the query string is where the domain travels.
    requests_mock.get(
        f"{BASE_URL}/data/devices",
        exc=requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='{urlsplit(BASE_URL).netloc}', port=443): "
            "Max retries exceeded with url: /data/devices?domain_prefix="
            f"{CANARY_DOMAIN_PREFIX}&page=1 (Caused by NewConnectionError('no route'))"
        ),
    )

    entry = canary_config_entry(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert_log_holds_the_line(records_of(caplog))


async def test_a_refused_domain_writes_no_identifier_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_entry: MockConfigEntry,
) -> None:
    """A 403 naming the domain in its own body reaches no record above DEBUG."""
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    register_devices(
        requests_mock,
        {
            "message": (
                f"Forbidden: {CANARY_USERNAME} does not belong to domain "
                f"'{CANARY_DOMAIN_PREFIX}' ({CANARY_DOMAIN_ID}), which owns "
                f"device {CANARY_SERIAL}"
            )
        },
        status_code=403,
    )
    await canary_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert_log_holds_the_line(caplog.records)


async def test_the_migration_writes_no_identifier_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Migrating entities writes their identifiers no higher than DEBUG."""
    caplog.set_level(logging.DEBUG)

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        data={
            "username": CANARY_USERNAME,
            "password": CANARY_PASSWORD,
            "domain_id": CANARY_DOMAIN_ID,
        },
        unique_id=CANARY_USERNAME,
    )
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)

    assert await async_migrate_entry(hass, entry)

    assert_log_holds_the_line(caplog.records)


async def test_the_config_flow_writes_no_identifier_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """Configuring an account writes neither its credentials nor its domain."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(
        "homeassistant.helpers.instance_id.async_get",
        _canary_instance_id,
    )
    register_domains(requests_mock, canary_domains_payload())
    register_devices(requests_mock, canary_devices_page())
    register_devices(requests_mock, canary_devices_page(), public=True)
    register_mint(requests_mock, body=_canary_mint_body())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"username": CANARY_USERNAME, "password": CANARY_PASSWORD},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"domain_prefix": CANARY_DOMAIN_PREFIX}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["api_key"] == CANARY_API_KEY
    mint = next(r for r in requests_mock.request_history if r.method == "POST")
    assert mint.json()["installation_id"] == CANARY_INSTALLATION_ID
    assert_log_holds_the_line(records_of(caplog))


async def _canary_instance_id(hass: HomeAssistant) -> str:  # noqa: ARG001
    return CANARY_INSTANCE_ID


def _canary_mint_body() -> dict[str, Any]:
    return {
        "key_id": CANARY_API_KEY.split("_")[1],
        "token": CANARY_API_KEY,
        "label": "Home Assistant",
        "tier": "standard",
        "created_at": "2026-11-30T10:00:00+00:00",
    }


def canary_api_key_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry on the public layer, carrying bait values."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "username": CANARY_USERNAME,
            "domain_prefix": CANARY_DOMAIN_PREFIX,
            CONF_AUTH_MODE: AUTH_MODE_API_KEY,
            "api_key": CANARY_API_KEY,
        },
        options={"generate_index": True},
        version=CONFIG_ENTRY_VERSION,
        unique_id=CANARY_USERNAME,
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_poll_with_a_key_writes_no_identifier_above_debug(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, requests_mock: Any
) -> None:
    """A full poll on the public layer writes the key nowhere and no identifier above DEBUG."""
    caplog.set_level(logging.DEBUG)
    register_devices(requests_mock, canary_devices_page(), public=True)

    entry = canary_api_key_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert_log_holds_the_line(records_of(caplog))


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"error": "invalid_token", "message": f"Unauthorized {CANARY_API_KEY}"}),
        (403, {"error": "client_error", "message": f"Invalid key {CANARY_API_KEY}"}),
        (
            403,
            {"error": f"Forbidden: {CANARY_API_KEY} not in '{CANARY_DOMAIN_PREFIX}'"},
        ),
        (500, {"error": f"server_error {CANARY_API_KEY}"}),
    ],
)
async def test_a_failed_request_with_a_key_writes_the_key_nowhere(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    status: int,
    body: dict[str, Any],
) -> None:
    """An error body quoting the key or the domain reaches no record, nor the reason HA stores."""
    caplog.set_level(logging.DEBUG)
    register_devices(requests_mock, body, status_code=status, public=True)

    entry = canary_api_key_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is not ConfigEntryState.LOADED
    assert CANARY_API_KEY not in str(entry.reason)
    assert_log_holds_the_line(records_of(caplog))


async def test_a_failed_revocation_writes_the_key_nowhere(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, requests_mock: Any
) -> None:
    """Removing an entry whose key cannot be revoked names neither the key nor the account."""
    caplog.set_level(logging.DEBUG)
    register_devices(requests_mock, canary_devices_page(), public=True)
    requests_mock.delete(
        f"{PUBLIC_URL}/keys/self",
        exc=requests.exceptions.ConnectionError(f"refused for {CANARY_API_KEY}"),
    )
    entry = canary_api_key_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert_log_holds_the_line(records_of(caplog))


async def test_the_dump_of_a_key_entry_carries_no_identifier(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """The diagnostics dump of an entry on the public layer holds the key back."""
    register_devices(requests_mock, canary_devices_page(), public=True)
    register_revoke(requests_mock)
    entry = canary_api_key_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert_dump_holds_the_line(diagnostics)


async def test_the_dump_carries_no_identifier(
    hass: HomeAssistant,
    canary_entry: MockConfigEntry,
) -> None:
    """The diagnostics dump of a healthy entry carries no bait value."""
    diagnostics = await async_get_config_entry_diagnostics(hass, canary_entry)

    assert_dump_holds_the_line(diagnostics)


async def test_the_dump_carries_no_identifier_from_last_exception(
    hass: HomeAssistant,
    canary_entry: MockConfigEntry,
) -> None:
    """An exception naming the domain in its text is scrubbed out of the dump."""
    coordinator = canary_entry.runtime_data
    coordinator.last_exception = RuntimeError(
        f"Access to Radoff domain '{CANARY_DOMAIN_PREFIX}' was refused for "
        f"{CANARY_USERNAME} on device {CANARY_SERIAL} ({CANARY_DOMAIN_ID})"
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, canary_entry)

    assert diagnostics["last_exception"] is not None
    assert_dump_holds_the_line(diagnostics)


def test_the_dump_redacts_what_the_three_layers_declare() -> None:
    """The dump holds back every declared field, whatever layer declares it."""
    assert TO_REDACT == SECRETS | PERSONAL | TENANT
    assert TO_REDACT == {
        "password",
        "api_key",
        "sub",
        "installation_id",
        "username",
        "domain_prefix",
        "domain_id",
        "device_id",
        "serial",
        "serial_number",
        "IdToken",
        "AccessToken",
        "RefreshToken",
        "unique_id",
        "title",
    }


def _seed_legacy_registry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Create the registries of a released installation, with bait identifiers."""
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, CANARY_SERIAL)},
        name="Canary device",
        manufacturer="Radoff",
        model="nowplus",
    )

    # One migrates, and the pair collides onto a single measure so the other
    # two outcomes - a removal and an entity left alone - are logged too.
    for slug in ("eco2", "airqualityindex", "airqualityindex_average"):
        entity_registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}-{CANARY_LEGACY_DEVICE_ID}-{slug}",
            suggested_object_id=f"canary_{slug}",
            config_entry=entry,
            device_id=device.id,
        )

    # No device, so no serial to key on: the path that warns about an entity
    # it cannot migrate.
    entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}-{CANARY_LEGACY_DEVICE_ID}-tvoc",
        suggested_object_id="canary_orphan",
        config_entry=entry,
    )


async def test_an_unknown_status_names_the_device_type_and_four_digits(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    canary_entry: MockConfigEntry,  # noqa: ARG001
) -> None:
    """The warning about an unknown status carries the type and four digits."""
    warnings = [
        record
        for record in records_of(caplog)
        if record.levelno == logging.WARNING
        and "canary-unknown-status" in record.getMessage()
    ]

    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "nowplus" in message
    assert CANARY_SERIAL[-4:] in message
    assert CANARY_SERIAL not in message


async def test_a_left_out_device_is_never_reported_above_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    canary_entry: MockConfigEntry,  # noqa: ARG001
) -> None:
    """Nothing above DEBUG reports the unknown status of a device left out for its type."""
    above_debug = [
        _rendered(record)
        for record in records_of(caplog)
        if record.name.startswith(_OURS)
        and record.levelno > logging.DEBUG
        and "canary-left-out-status" in _rendered(record)
    ]

    assert above_debug == []


async def test_a_device_this_version_does_not_model_is_named_at_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    canary_entry: MockConfigEntry,  # noqa: ARG001
) -> None:
    """The nested device nobody can act on is reported at DEBUG, by the last four characters of its serial."""
    naming_it = [
        record
        for record in records_of(caplog)
        if short_serial(CANARY_NESTED_SERIAL) in record.getMessage()
    ]

    assert naming_it
    assert {record.levelno for record in naming_it} == {logging.DEBUG}
    assert "does not model" in naming_it[0].getMessage()


async def test_a_domain_with_no_prefix_is_reported_by_its_keys(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    requests_mock: Any,
    canary_auth: None,  # noqa: ARG001
) -> None:
    """An element the flow cannot use is reported by its keys, not its contents."""
    caplog.set_level(logging.DEBUG)
    register_domains(requests_mock, canary_domains_payload())
    register_devices(requests_mock, canary_devices_page())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"username": CANARY_USERNAME, "password": CANARY_PASSWORD},
    )

    skipped = [
        record for record in caplog.records if "no prefix" in record.getMessage()
    ]

    assert len(skipped) == 1
    message = skipped[0].getMessage()
    assert "['domain', 'role']" in message
    assert CANARY_DOMAIN_ID not in message
    assert CANARY_PASSWORD not in message


async def test_the_migration_reports_what_it_did_without_naming_identifiers(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One summary line counts what a migration migrated, removed and left alone."""
    caplog.set_level(logging.DEBUG)

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        data={
            "username": CANARY_USERNAME,
            "password": CANARY_PASSWORD,
            "domain_id": CANARY_DOMAIN_ID,
        },
        unique_id=CANARY_USERNAME,
    )
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)

    assert await async_migrate_entry(hass, entry)

    summaries = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "entity migration" in record.getMessage()
    ]

    assert len(summaries) == 1
    message = summaries[0].getMessage()
    assert "2 migrated, 1 removed as duplicates, 1 left alone" in message
    assert "1 with no device to read a serial from" in message


async def test_a_migration_with_nothing_to_do_says_so_at_debug(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    canary_entry: MockConfigEntry,  # noqa: ARG001
) -> None:
    """The summary of a run that touched nothing stays out of a default log."""
    summaries = [
        record
        for record in records_of(caplog)
        if "entity migration" in record.getMessage()
    ]

    assert summaries
    assert {record.levelno for record in summaries} == {logging.DEBUG}


def test_the_message_shown_on_a_refused_domain_names_no_domain() -> None:
    """What the interface shows on a 403 is a translation, so it names nothing."""
    strings = json.loads(
        (
            Path(__file__).resolve().parent.parent
            / "custom_components"
            / DOMAIN
            / "strings.json"
        ).read_text(encoding="utf-8")
    )

    message = strings["exceptions"]["domain_access_denied"]["message"]

    assert "{" not in message


def test_debug_logging_turns_on_this_integration_only() -> None:
    """Enabling debug for the integration reaches no library that logs Cognito tokens."""
    manifest = json.loads(
        (
            Path(__file__).parent.parent
            / "custom_components"
            / DOMAIN
            / "manifest.json"
        ).read_text(encoding="utf-8")
    )

    assert manifest["loggers"] == [f"custom_components.{DOMAIN}"]


@pytest.fixture
def refusing_url(
    socket_enabled: None,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Return an https URL on the loopback whose port refuses every connection."""
    # The backoff between retries only slows the test down: nothing is logged.
    monkeypatch.setattr(Retry, "sleep", lambda *_args, **_kwargs: None)

    # Bound but not listening: the port answers every connection with a
    # refusal, and no other process can take it while the test runs.
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        yield f"https://127.0.0.1:{held.getsockname()[1]}"


@pytest.fixture
def loopback_is_radoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the loopback one of the hosts the integration treats as Radoff's."""
    monkeypatch.setattr(
        "custom_components.radoff.api.client._RADOFF_HOSTS",
        frozenset({"127.0.0.1"}),
    )


def _refused_device_list(base_url: str) -> None:
    """Ask a refusing Radoff host for the canary domain's devices, retries included."""
    client = PublicAPI(
        CANARY_API_KEY, domain_prefix=CANARY_DOMAIN_PREFIX, base_url=base_url
    )
    with pytest.raises(requests.exceptions.ConnectionError):
        client.get_devices()


@pytest.mark.usefixtures("loopback_is_radoff")
def test_a_retry_towards_radoff_names_the_domain_at_debug_only(
    caplog: pytest.LogCaptureFixture, refusing_url: str
) -> None:
    """The HTTP library's retries towards Radoff reach the log at DEBUG, on this integration's logger."""
    caplog.set_level(logging.DEBUG)

    _refused_device_list(refusing_url)

    carrying = [
        record for record in caplog.records if CANARY_DOMAIN_PREFIX in _rendered(record)
    ]
    assert [record for record in carrying if record.levelno > logging.DEBUG] == []
    retries = [
        record
        for record in carrying
        if record.name.startswith(_OURS) and "Retrying" in record.getMessage()
    ]
    assert len(retries) == 2
    assert_log_holds_the_line(caplog.records)


@pytest.mark.usefixtures("loopback_is_radoff")
def test_a_retry_towards_radoff_writes_nothing_while_debug_is_off(
    caplog: pytest.LogCaptureFixture, refusing_url: str
) -> None:
    """With DEBUG off, the retries towards Radoff reach no handler at all."""
    caplog.set_level(logging.INFO)

    # A handler that lets every level through, as Home Assistant's do: only
    # the logger's own level keeps a DEBUG record out.
    caplog.handler.setLevel(logging.NOTSET)

    _refused_device_list(refusing_url)

    assert [
        _rendered(record)
        for record in caplog.records
        if CANARY_DOMAIN_PREFIX in _rendered(record) or "Retrying" in _rendered(record)
    ] == []


def test_a_retry_towards_another_host_keeps_its_warning(
    caplog: pytest.LogCaptureFixture, refusing_url: str
) -> None:
    """A retry towards a host that is not Radoff's stays urllib3's own WARNING."""
    caplog.set_level(logging.DEBUG)

    # A client of this integration exists, so whatever it installs is in place.
    PublicAPI(CANARY_API_KEY)
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(total=1)))
    with pytest.raises(requests.exceptions.ConnectionError):
        session.get(f"{refusing_url}/elsewhere", timeout=5)

    warnings = [
        record
        for record in caplog.records
        if record.name == "urllib3.connectionpool" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "Retrying" in warnings[0].getMessage()


def _urllib3_filters() -> dict[str, int]:
    """Return how many filters of this integration each urllib3 logger it watches holds."""
    return {
        name: sum(
            type(installed).__module__.startswith(_OURS)
            for installed in logging.getLogger(name).filters
        )
        for name in ("urllib3.connectionpool", "urllib3.connection")
    }


async def test_the_urllib3_filter_is_installed_once_and_kept(
    hass: HomeAssistant, requests_mock: Any
) -> None:
    """Two entries and a reload leave one filter on each urllib3 logger, still there once both unload."""
    register_devices(requests_mock, canary_devices_page(), public=True)
    first = canary_api_key_entry(hass)
    second = MockConfigEntry(
        domain=DOMAIN,
        data=dict(first.data),
        options=dict(first.options),
        version=CONFIG_ENTRY_VERSION,
        unique_id="second.user@canary.invalid",
    )
    second.add_to_hass(hass)

    # Setting up one entry sets up every entry of the integration.
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert second.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_reload(first.entry_id)
    await hass.async_block_till_done()

    assert _urllib3_filters() == {"urllib3.connectionpool": 1, "urllib3.connection": 1}

    for entry in (first, second):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _urllib3_filters() == {"urllib3.connectionpool": 1, "urllib3.connection": 1}


# A device list with a header line that has no colon: the response parses,
# and urllib3 reports the line it could not read as a header.
_MALFORMED_HEADERS_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: 15\r\n"
    b"Connection: close\r\n"
    b"not a header line\r\n"
    b"\r\n"
    b'{"devices": []}'
)


@pytest.fixture
def malformed_headers_url(
    socket_enabled: None,  # noqa: ARG001
) -> Iterator[str]:
    """Return a URL on the loopback that answers one request with a malformed header."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def answer_once() -> None:
            connection, _ = listener.accept()
            with connection:
                received = b""
                while b"\r\n\r\n" not in received:
                    received += connection.recv(4096)
                connection.sendall(_MALFORMED_HEADERS_RESPONSE)

        server = threading.Thread(target=answer_once)
        server.start()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        server.join(timeout=5)


@pytest.mark.usefixtures("loopback_is_radoff")
def test_malformed_headers_from_radoff_name_the_domain_at_debug_only(
    caplog: pytest.LogCaptureFixture, malformed_headers_url: str
) -> None:
    """The HTTP library's report of a malformed header from Radoff reaches the log at DEBUG, on this integration's logger."""
    caplog.set_level(logging.DEBUG)
    client = PublicAPI(
        CANARY_API_KEY,
        domain_prefix=CANARY_DOMAIN_PREFIX,
        base_url=malformed_headers_url,
    )

    assert client.get_devices() == []

    carrying = [
        record for record in caplog.records if CANARY_DOMAIN_PREFIX in _rendered(record)
    ]
    assert [record for record in carrying if record.levelno > logging.DEBUG] == []
    reports = [
        record
        for record in carrying
        if record.name.startswith(_OURS)
        and "Failed to parse headers" in record.getMessage()
    ]
    assert len(reports) == 1
    assert_log_holds_the_line(caplog.records)


def test_malformed_headers_from_another_host_keep_their_warning(
    caplog: pytest.LogCaptureFixture, malformed_headers_url: str
) -> None:
    """A malformed header from a host that is not Radoff's stays urllib3's own WARNING."""
    caplog.set_level(logging.DEBUG)

    # A client of this integration exists, so whatever it installs is in place.
    PublicAPI(CANARY_API_KEY)
    response = requests.get(f"{malformed_headers_url}/elsewhere", timeout=5)

    assert response.json() == {"devices": []}
    warnings = [
        record
        for record in caplog.records
        if record.name == "urllib3.connection" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "Failed to parse headers" in warnings[0].getMessage()


def _installed_urllib3_filter() -> logging.Filter:
    """Return the filter a client of this integration puts on urllib3's loggers."""
    PublicAPI(CANARY_API_KEY)
    return next(
        installed
        for installed in logging.getLogger("urllib3.connection").filters
        if isinstance(installed, logging.Filter)
        and type(installed).__module__.startswith(_OURS)
    )


def _header_error() -> tuple[type[BaseException], BaseException, None]:
    """Return the `exc_info` of a malformed header, as urllib3 logs it."""
    error = HeaderParsingError(defects=[], unparsed_data="not a header line")
    return type(error), error, None


@pytest.mark.parametrize(
    ("args", "exc_info"),
    [
        ((), _header_error()),
        ((42, "defects"), _header_error()),
        ((f"{BASE_URL}/data/devices", "defects"), None),
        ((f"{BASE_URL}/data/devices", "defects"), (ValueError, ValueError(), None)),
        (("http://[abc/data/devices", "defects"), _header_error()),
    ],
    ids=["no-args", "no-url", "no-error", "other-error", "malformed-url"],
)
def test_the_urllib3_filter_lets_through_what_it_cannot_read(
    args: tuple[Any, ...],
    exc_info: tuple[type[BaseException], BaseException, None] | None,
) -> None:
    """A urllib3 record with no readable Radoff host passes the filter untouched, without raising."""
    record = logging.LogRecord(
        "urllib3.connection",
        logging.WARNING,
        __file__,
        1,
        "Failed to parse headers (url=%s): %s",
        args,
        exc_info,
    )
    before = dict(record.__dict__)

    assert _installed_urllib3_filter().filter(record) is True
    assert record.__dict__ == before
