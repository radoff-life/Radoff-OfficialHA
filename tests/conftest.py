"""
Shared fixtures and helpers for the suite.

The API is mocked at the transport level: `requests_mock` for HTTP,
`AWSSRP.authenticate_user` for the Cognito handshake, the botocore client call
for the token refresh.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator
from http import HTTPStatus
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from botocore.client import BaseClient
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pycognito.aws_srp import AWSSRP
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.radoff.const import DEFAULT_BASE_URL

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# Base URL the mocked transport answers on: production, the default. Read
# from const.py instead of being spelled out again: a suite that hardcoded
# its own copy would keep passing after a change that never reached the
# client. The *paths* below stay literal on purpose - those are what the
# tests are pinning.
BASE_URL = DEFAULT_BASE_URL

# The public layer lives under a base path of the same host.
PUBLIC_URL = f"{BASE_URL}/public/v1"

# Synthetic: the shape `rdf_<32 hex key_id>_<43-char base64url secret>`, with
# a `_` inside the secret as real ones may have.
API_KEY = (
    "rdf_0123456789abcdef0123456789abcdef_U3ludGhldGljX3NlY3JldF9vZl90aGlzX3N1aXRlMDE"
)

# The Cognito `sub` every synthetic IdToken carries unless a test sets one.
USER_SUB = "5a1b2c3d-0000-4000-8000-00000000c0de"

# How Home Assistant reports a custom integration using an API it has
# deprecated: from `report_usage`, and for deprecated constants, functions
# and aliases. Outside tests both are only a log line.
DEPRECATED_USE = re.compile(
    r"Detected that custom integration 'radoff'|The deprecated .+ was \w+ from radoff\b"
)


@pytest.fixture(autouse=True)
def _fail_on_deprecated_use(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail any test during which Home Assistant reports a deprecated API use by `radoff`."""
    yield
    reports = [
        record.getMessage()
        for phase in ("setup", "call")
        for record in caplog.get_records(phase)
        if DEPRECATED_USE.search(record.getMessage())
    ]
    assert not reports, reports


def load_fixture(name: str) -> Any:
    """Return the parsed JSON body of `tests/fixtures/<name>`."""
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def load_devices_fixture(name: str) -> dict[str, Any]:
    """Return a `devices_*.json` page with `telemetry.timestamp` and
    `connection_status_updated_at` moved to now, so no assertion depends on
    the fixture's age. A test wanting a specific age sets it itself."""
    payload = load_fixture(name)
    now = datetime.now(UTC).isoformat()
    for device in payload.get("devices", []):
        if isinstance(device.get("telemetry"), dict):
            device["telemetry"]["timestamp"] = now
        if device.get("connection_status_updated_at") is not None:
            device["connection_status_updated_at"] = now
    return payload


def make_id_token(domain_ids: list[str], *, sub: str = USER_SUB) -> str:
    """Build an unsigned, JWT-shaped Cognito IdToken carrying `sub` and `d_<uuid>` claims."""
    header = _b64url({"alg": "none", "typ": "JWT"})
    payload = {"sub": sub} | {f"d_{domain_id}": True for domain_id in domain_ids}
    return f"{header}.{_b64url(payload)}.fake-signature"


def _b64url(obj: dict[str, Any]) -> str:
    raw = json.dumps(obj).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def auth_result(
    id_token: str,
    *,
    access_token: str = "access-token-0",
    refresh_token: str = "refresh-token-0",
    expires_in: int = 3600,
) -> dict[str, Any]:
    """Build a Cognito `AuthenticationResult`-shaped dict for a successful login."""
    return {
        "AuthenticationResult": {
            "IdToken": id_token,
            "AccessToken": access_token,
            "RefreshToken": refresh_token,
            "ExpiresIn": expires_in,
            "TokenType": "Bearer",
        }
    }


def patch_authenticate_user(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: dict[str, Any] | None = None,
    exception: Exception | None = None,
) -> None:
    """Patch the SRP handshake, the one seam that would otherwise talk to Cognito."""

    def _fake_authenticate_user(self: AWSSRP) -> dict[str, Any]:  # noqa: ARG001
        if exception is not None:
            raise exception
        return result

    monkeypatch.setattr(AWSSRP, "authenticate_user", _fake_authenticate_user)


def patch_cognito_refresh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: dict[str, Any] | None = None,
    exception: Exception | None = None,
) -> None:
    """Patch the Cognito `GetTokensFromRefreshToken` call, leaving the client real."""
    original = BaseClient._make_api_call  # noqa: SLF001

    def _fake_make_api_call(
        self: BaseClient, operation_name: str, api_params: dict[str, Any]
    ) -> dict[str, Any]:
        if operation_name != "GetTokensFromRefreshToken":
            return original(self, operation_name, api_params)
        if exception is not None:
            raise exception
        return result

    monkeypatch.setattr(BaseClient, "_make_api_call", _fake_make_api_call)


def register_domains(
    requests_mock: Any, payload: dict[str, Any], *, base_url: str = BASE_URL
) -> None:
    """Mock the discovery call, `GET /data/user/me/domains`."""
    requests_mock.get(f"{base_url}/data/user/me/domains", json=payload)


def register_devices(
    requests_mock: Any,
    *pages: dict[str, Any],
    status_code: int = 200,
    base_url: str = BASE_URL,
    with_schema: bool = True,
    public: bool = False,
) -> None:
    """Mock `GET /data/devices` (or the public layer's), one payload per page in
    order; with a non-200 status the first payload is the error body every page
    answers with."""
    bodies = list(pages) or [{}]

    def _page_body(request: Any, context: Any) -> dict[str, Any]:
        context.status_code = status_code
        if status_code != HTTPStatus.OK:
            return bodies[0]
        requested = int(request.qs.get("page", ["1"])[0])
        return bodies[min(requested, len(bodies)) - 1]

    path = "/public/v1/devices" if public else "/data/devices"
    requests_mock.get(f"{base_url}{path}", json=_page_body)

    if with_schema:
        register_measures_ranges(requests_mock, base_url=base_url, public=public)


def register_measures_ranges(
    requests_mock: Any,
    *,
    base_url: str = BASE_URL,
    payloads: dict[str, Any] | None = None,
    status_code: int | None = None,
    public: bool = False,
) -> None:
    """Mock `GET /analytics/measures-ranges` from `fixtures/measures_ranges/`, or
    the public layer's from `fixtures/public/measures_ranges/`; `register_devices`
    registers it, and `payloads`/`status_code` override it."""
    if public:
        _register_public_measures_ranges(
            requests_mock, base_url=base_url, payloads=payloads, status_code=status_code
        )
        return

    def _schema_body(request: Any, context: Any) -> Any:
        device_type = request.qs.get("device_type", [None])[0]
        if status_code is not None:
            context.status_code = status_code
        if payloads is not None:
            context.status_code = status_code or HTTPStatus.OK
            return payloads.get(device_type, {})

        name = "all" if device_type is None else device_type
        try:
            payload = load_fixture(f"measures_ranges/{name}.json")
        except FileNotFoundError:
            context.status_code = HTTPStatus.NOT_FOUND
            return load_fixture("errors/measures_ranges_unknown_type.json")

        # The `life` fixture is an error body, not a schema - the API serves
        # no schema for that type - and is recognisable by `available`.
        if isinstance(payload, dict) and "available" in payload:
            context.status_code = HTTPStatus.NOT_FOUND
        return payload

    requests_mock.get(f"{base_url}/analytics/measures-ranges", json=_schema_body)


def _register_public_measures_ranges(
    requests_mock: Any,
    *,
    base_url: str,
    payloads: dict[str, Any] | None,
    status_code: int | None,
) -> None:
    """Mock the public `measures-ranges`, whose catalogue carries no `pos`."""

    def _schema_body(request: Any, context: Any) -> Any:
        device_type = request.qs.get("device_type", [None])[0]
        context.status_code = status_code or HTTPStatus.OK
        if payloads is not None:
            return payloads.get(device_type, {})
        try:
            return load_fixture(f"public/measures_ranges/{device_type}.json")
        except FileNotFoundError:
            context.status_code = HTTPStatus.NOT_FOUND
            return load_fixture("public/errors/unknown_device_type.json")

    requests_mock.get(f"{base_url}/public/v1/measures-ranges", json=_schema_body)


def register_public_domains(
    requests_mock: Any, *pages: dict[str, Any], base_url: str = BASE_URL
) -> None:
    """Mock the public `GET user/me/domains`, one payload per page in order."""
    bodies = list(pages)

    def _page_body(request: Any, context: Any) -> dict[str, Any]:  # noqa: ARG001
        requested = int(request.qs.get("page", ["1"])[0])
        return bodies[min(requested, len(bodies)) - 1]

    requests_mock.get(f"{base_url}/public/v1/user/me/domains", json=_page_body)


def register_mint(
    requests_mock: Any,
    *,
    status_code: int = HTTPStatus.CREATED,
    body: dict[str, Any] | None = None,
    base_url: str = BASE_URL,
) -> None:
    """Mock `POST /public/v1/keys`, answering a freshly minted `API_KEY` by default."""
    requests_mock.post(
        f"{base_url}/public/v1/keys",
        status_code=status_code,
        json=body
        if body is not None
        else {
            "key_id": API_KEY.split("_")[1],
            "token": API_KEY,
            "label": "Home Assistant",
            "tier": "standard",
            "created_at": "2026-11-30T10:00:00+00:00",
        },
    )


def register_revoke(
    requests_mock: Any,
    *,
    status_code: int = HTTPStatus.NO_CONTENT,
    base_url: str = BASE_URL,
) -> None:
    """Mock `DELETE /public/v1/keys/self`."""
    requests_mock.delete(f"{base_url}/public/v1/keys/self", status_code=status_code)


@pytest.fixture
def config_entry_v1_data() -> dict[str, Any]:
    """Config entry `data` shaped as VERSION 1: Cognito fields still present."""
    return {
        "username": "user@example.com",
        "password": "hunter2",
        "client_id": "legacy-client-id",
        "pool_id": "legacy-pool-id",
        "pool_region": "eu-west-1",
        "generate_index": False,
    }


@pytest.fixture
def config_entry_v2_data() -> dict[str, Any]:
    """Config entry `data` shaped as VERSION 2: no Cognito fields, domain as a UUID."""
    return {
        "username": "user@example.com",
        "password": "hunter2",
        "domain_id": "aaaaaaaa-0000-0000-0000-000000000001",
    }


@pytest.fixture
def config_entry_v3_data() -> dict[str, Any]:
    """Config entry `data` shaped as VERSION 3: a `domain_prefix`, the current shape."""
    return {
        "username": "user@example.com",
        "password": "hunter2",
        "domain_prefix": "home1234",
    }


# The entity/device registry of a real installation running the released
# version, measured entry by entry: two devices, sixteen entities each, 32
# `unique_id`s of the form `radoff-{device_uuid}-{slug}`.
#
# The *shape* is the measured one - the exact slug set, the `-index` suffix
# on the seven qualitative siblings, the Italian `entity_id`s the released
# version's friendly names slugified to, and the fact that the AQI has no
# `-index` sibling while eco2 does. The identifiers themselves are
# synthetic: what the migration has to get right is the structure, and a
# real account's device UUIDs are not something to commit to a public
# repository.
REGISTRY_RELEASED_BACKUP = FIXTURES_DIR / "registry_released_backup.json"

# The registry raelix's 2.0.1 leaves behind, read off its source rather than
# measured: one Now+, its measures and `-index` siblings already keyed on the
# serial, plus its two diagnostic entities, one of them a `binary_sensor`.
REGISTRY_RAELIX_2_0_1 = FIXTURES_DIR / "registry_raelix_2_0_1.json"


def seed_released_registry(
    hass: Any,
    config_entry: Any,
    *,
    slugs: dict[str, list[str]] | None = None,
    unit_overrides: dict[str, str] | None = None,
    registry_fixture: Path = REGISTRY_RELEASED_BACKUP,
) -> dict[str, str]:
    """Recreate a released installation's registries and return
    `{unique_id: entity_id}`. `slugs` narrows what is created per serial,
    `unit_overrides` sets a user display-unit override on the named entities,
    `registry_fixture` picks the installation."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.radoff.const import DOMAIN

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    payload = json.loads(registry_fixture.read_text(encoding="utf-8"))

    created: dict[str, str] = {}

    for device in payload["devices"]:
        serial = device["serial_number"]
        wanted = None if slugs is None else set(slugs.get(serial, []))

        device_entry = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, serial)},
            name=device["name"],
            manufacturer="Radoff",
            model=device["device_type"],
        )

        for entity in device["entities"]:
            if wanted is not None and entity["slug"] not in wanted:
                continue

            platform, _, object_id = entity["entity_id"].partition(".")
            entry = entity_registry.async_get_or_create(
                platform,
                DOMAIN,
                entity["unique_id"],
                suggested_object_id=object_id,
                config_entry=config_entry,
                device_id=device_entry.id,
            )
            created[entity["unique_id"]] = entry.entity_id

            override = (unit_overrides or {}).get(entity["slug"])
            if override:
                entity_registry.async_update_entity_options(
                    entry.entity_id, "sensor", {"unit_of_measurement": override}
                )

    return created


@pytest.fixture(autouse=True)
def _fixed_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the clock so `CognitoSession`'s expiry math is deterministic."""
    frozen = time.time()
    monkeypatch.setattr(time, "time", lambda: frozen)


@pytest.fixture
async def repairs_client(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> TestClient:
    """Return an authenticated HTTP client, with the repairs views registered."""
    assert await async_setup_component(hass, "repairs", {})
    return await hass_client()
