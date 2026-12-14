"""
Redaction and coverage of the diagnostics dump.

Covers: every TO_REDACT value redacted, the troubleshooting cases, the left-out
types counted without serials, a meta-test proving the check can fail, the
integration version and no blocking call Home Assistant detects.
"""

import asyncio
import builtins
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant import block_async_io
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from custom_components.radoff import diagnostics  # noqa: E402
from custom_components.radoff.api.models import (  # noqa: E402
    RadoffDevice,
    Reading,
)
from custom_components.radoff.coordinator import RadoffData  # noqa: E402

# Values a leak of any TO_REDACT'd field would surface as - each one placed
# in `data`, `title`, `unique_id`, a device identifier, or a token, so the
# test cannot pass by accident just because nothing happens to be sensitive.
SECRET_USERNAME = "someone@example.com"
SECRET_PASSWORD = "super-secret-password"  # noqa: S105
SECRET_DOMAIN_ID = "11111111-1111-1111-1111-111111111111"
SECRET_DOMAIN_PREFIX = "acme4269"
SECRET_SERIAL = "RADOFF-SERIAL-0042"  # gitleaks:allow
SECRET_UNIQUE_ID = "radoff-account-unique-id"
SECRET_TITLE = "someone@example.com (domain X)"
SECRET_ID_TOKEN = "id-token-value"  # noqa: S105
SECRET_ACCESS_TOKEN = "access-token-value"  # noqa: S105
SECRET_REFRESH_TOKEN = "refresh-token-value"  # noqa: S105

ALL_SECRETS = [
    SECRET_USERNAME,
    SECRET_PASSWORD,
    SECRET_DOMAIN_ID,
    SECRET_DOMAIN_PREFIX,
    SECRET_SERIAL,
    SECRET_UNIQUE_ID,
    SECRET_TITLE,
    SECRET_ID_TOKEN,
    SECRET_ACCESS_TOKEN,
    SECRET_REFRESH_TOKEN,
]


@dataclass
class _FakeCoordinator:
    """Duck-typed stand-in for RadoffCoordinator - only what diagnostics.py reads."""

    data: RadoffData
    last_update_success: bool
    last_exception: Exception | None
    update_interval: timedelta


def _build_entry() -> ConfigEntry:
    now = datetime.now(UTC)
    return ConfigEntry(
        created_at=now,
        data={
            "username": SECRET_USERNAME,
            "password": SECRET_PASSWORD,
            # The key a version-3 entry carries, and beside it the one an
            # entry written before the migration still has on disk. Both
            # are the customer's tenant, and a diagnostics file is
            # something users attach to public issues.
            "domain_prefix": SECRET_DOMAIN_PREFIX,
            "domain_id": SECRET_DOMAIN_ID,
            # Tokens don't actually live in config_entry.data today, but
            # TO_REDACT covers them defensively - assert they'd be caught
            # here too, wherever they end up nested.
            "IdToken": SECRET_ID_TOKEN,
            "AccessToken": SECRET_ACCESS_TOKEN,
            "RefreshToken": SECRET_REFRESH_TOKEN,
        },
        discovery_keys={},
        domain="radoff",
        minor_version=1,
        modified_at=now,
        options={"generate_index": True, "scan_interval": 60},
        source="user",
        state=ConfigEntryState.LOADED,
        subentries_data=(),
        title=SECRET_TITLE,
        unique_id=SECRET_UNIQUE_ID,
        version=3,
    )


def _build_data() -> RadoffData:
    now = datetime.now(UTC)
    healthy_device = RadoffDevice(
        serial_number=SECRET_SERIAL,
        device_type="nowplus",
        name="Living room",
        readings={
            "internal_temperature": Reading(
                name="internal_temperature",
                value=21.5,
                measured_at=now,
            ),
        },
        connection_status="connected",
        firmware_version="0.3.1",
        telemetry_timestamp=now,
        stale=False,
    )
    stale_device = RadoffDevice(
        serial_number="RADOFF-SERIAL-0099",
        device_type="nowplus",
        name="Bedroom",
        readings={},
        connection_status="disconnected",
        firmware_version="0.3.1",
        stale=True,
    )
    return RadoffData(
        controller_name="cloud_poller",
        generate_index=True,
        devices=[healthy_device, stale_device],
    )


def test_diagnostics_redacts_all_sensitive_fields() -> None:
    """No TO_REDACT value survives anywhere in the serialized tree."""
    entry = _build_entry()
    entry.runtime_data = _FakeCoordinator(
        data=_build_data(),
        last_update_success=False,
        # Real Auth*Error messages (api/auth.py) are static, generic strings
        # that never interpolate the username/password - matched here rather
        # than an exception that embeds a secret, which no code path in this
        # integration actually raises.
        last_exception=Exception(
            "The configured Radoff credentials are no longer valid."
        ),
        update_interval=timedelta(seconds=60),
    )

    result = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(hass=None, entry=entry)
    )
    serialized = json.dumps(result)

    for secret in ALL_SECRETS:
        assert secret not in serialized, f"leaked secret value: {secret!r}"


def test_diagnostics_covers_troubleshooting_cases() -> None:
    """The dump makes zero entities, an unavailable entity and an auth error visible."""
    entry = _build_entry()
    entry.runtime_data = _FakeCoordinator(
        data=_build_data(),
        last_update_success=False,
        last_exception=Exception("Authentication error: invalid credentials"),
        update_interval=timedelta(seconds=60),
    )

    result = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(hass=None, entry=entry)
    )

    assert result["last_update_success"] is False
    assert result["last_exception"]
    devices = result["data"]["devices"]
    assert any(device["stale"] is True for device in devices)

    # The two fields that tell "no telemetry this cycle" apart from
    # "offline" are both in the dump: a support dump is exactly where that
    # distinction has to be readable.
    assert {device["connection_status"] for device in devices} == {
        "connected",
        "disconnected",
    }
    assert all("telemetry_timestamp" in device for device in devices)
    assert all(device["firmware_version"] == "0.3.1" for device in devices)
    healthy = next(device for device in devices if device["stale"] is False)
    assert healthy["readings"]["internal_temperature"]["value"] == 21.5

    entry_zero = _build_entry()
    entry_zero.runtime_data = _FakeCoordinator(
        data=RadoffData(
            controller_name="cloud_poller", generate_index=True, devices=[]
        ),
        last_update_success=True,
        last_exception=None,
        update_interval=timedelta(seconds=60),
    )
    result_zero = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(hass=None, entry=entry_zero)
    )
    assert result_zero["data"]["devices"] == []


def test_diagnostics_fails_if_a_sensitive_field_is_added_unredacted() -> None:
    """A sensitive field left out of TO_REDACT does show up, so the check can fail."""
    from homeassistant.components.diagnostics import async_redact_data

    leaked = async_redact_data({"password": SECRET_PASSWORD}, to_redact=set())
    assert leaked["password"] == SECRET_PASSWORD


def test_diagnostics_counts_the_left_out_types_without_their_serials() -> None:
    """The dump counts left-out devices per type, and no left-out serial reaches it."""
    left_out = {
        "RADOFF-SERIAL-0777": "sismoff",
        "RADOFF-SERIAL-0778": "sismoff",
        "RADOFF-SERIAL-0779": "now",
    }
    data = _build_data()
    data.ignored_devices = left_out
    entry = _build_entry()
    entry.runtime_data = _FakeCoordinator(
        data=data,
        last_update_success=False,
        last_exception=Exception("Unexpected error naming RADOFF-SERIAL-0777"),
        update_interval=timedelta(seconds=60),
    )

    result = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(hass=None, entry=entry)
    )

    assert result["data"]["ignored_device_types"] == {"now": 1, "sismoff": 2}
    serialized = json.dumps(result)
    assert not any(serial in serialized for serial in left_out)


def test_diagnostics_reports_the_manifest_version() -> None:
    """The dump's integration_version is the version in manifest.json."""
    manifest = json.loads(
        (REPO_ROOT / "custom_components" / "radoff" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    entry = _build_entry()
    entry.runtime_data = _FakeCoordinator(
        data=_build_data(),
        last_update_success=True,
        last_exception=None,
        update_interval=timedelta(seconds=60),
    )

    result = asyncio.run(
        diagnostics.async_get_config_entry_diagnostics(hass=None, entry=entry)
    )

    assert result["integration_version"] == manifest["version"]


@pytest.mark.usefixtures("disable_block_async_io")
async def test_diagnostics_does_not_block_the_event_loop(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Building the dump trips none of Home Assistant's blocking-call checks."""
    entry = _build_entry()
    entry.runtime_data = _FakeCoordinator(
        data=_build_data(),
        last_update_success=True,
        last_exception=None,
        update_interval=timedelta(seconds=60),
    )

    unpatched_open = builtins.open
    unpatched_read_text = Path.read_text
    # Home Assistant leaves open and read_text unchecked under a test runner.
    monkeypatch.setattr(block_async_io, "_IN_TESTS", False)
    block_async_io.enable()
    # The two calls the manifest read used are now watched, so a clean log
    # below means something.
    assert builtins.open is not unpatched_open
    assert Path.read_text is not unpatched_read_text

    # DEBUG too: a repeated offence is logged below WARNING.
    with caplog.at_level(logging.DEBUG, logger="homeassistant.util.loop"):
        await diagnostics.async_get_config_entry_diagnostics(hass, entry)

    assert not [
        record
        for record in caplog.records
        if record.name == "homeassistant.util.loop"
        and "Detected blocking call" in record.getMessage()
    ]
