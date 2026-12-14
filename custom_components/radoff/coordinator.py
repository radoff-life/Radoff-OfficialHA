"""The Radoff coordinators: the API poll and the radon statistics."""

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import requests
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder import get_instance, is_entity_recorded
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import CONF_API_KEY, CONF_SCAN_INTERVAL, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import RadiationConcentrationConverter
from sqlalchemy.exc import SQLAlchemyError

from .api import (
    APIAuthError,
    APIDomainAccessError,
    APIKeyNotReadyError,
    APIRateLimitError,
    APIServerError,
    APIUnknownDeviceTypeError,
    AuthChallengeRequiredError,
    AuthExpiredError,
    AuthInvalidError,
    AuthUnavailableError,
    RadoffDevice,
    api_for_entry,
)
from .const import (
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ERROR_DOMAIN_ACCESS_DENIED,
    ISSUE_MISSING_DOMAIN_PREFIX,
    POLL_JITTER_FRACTION,
    RADON_FIELD,
    SCHEMA_RETRY_SECONDS,
    UPDATE_TIMEOUT_FACTOR,
    translated,
)
from .issues import (
    async_create_domain_access_denied_issue,
    async_forget_api_key_not_ready,
    async_note_api_key_not_ready,
    async_sync_unsupported_devices_issue,
)
from .radon import (
    WINDOW_ANNUAL,
    HourlyRadon,
    RadonStats,
    compute_radon_stats,
    hourly_rows,
)
from .redact import scrub, short_serial
from .schema import MeasureSpec, build_specs

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry

    from . import RadoffConfigEntry

_LOGGER = logging.getLogger(__name__)


def _stable_fraction(seed: str) -> float:
    """
    Return a number in [0, 1) that is always the same for the same `seed`.

    Neither `random` nor `hash()` would do: one redraws every restart, the
    other every process, and an offset that moves on restart puts every
    installation that just restarted back in lockstep. No cryptographic claim
    is made here.
    """
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") / 2**32


@dataclass
class RadoffData:
    """Class to hold api data."""

    controller_name: str
    generate_index: bool
    devices: list[RadoffDevice]
    # Serial -> type of every device this poll left out for its type.
    ignored_devices: dict[str, str] = field(default_factory=dict)


class RadoffCoordinator(DataUpdateCoordinator[RadoffData]):
    """The implementation of the Radoff coordinator."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        self.username = config_entry.data[CONF_USERNAME]
        self._api_key = config_entry.data.get(CONF_API_KEY)

        # Repeated from setup so no other caller can reach the bare
        # `KeyError` this replaces, which Home Assistant never retries.
        domain_prefix = config_entry.data.get(CONF_DOMAIN_PREFIX)
        if not domain_prefix:
            msg = f"Config entry {config_entry.entry_id} has no {CONF_DOMAIN_PREFIX}"
            raise ConfigEntryError(
                msg,
                translation_domain=DOMAIN,
                translation_key=ISSUE_MISSING_DOMAIN_PREFIX,
            )
        self.domain_prefix = domain_prefix

        # generate_index and scan_interval live in options, not data: they are
        # user preferences, not connection data.
        self.generate_index = config_entry.options.get(CONF_INDEX, True)

        self.poll_interval = config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            # Home Assistant writes this name on every cycle and on every
            # failed one: the entry id tells two entries apart, its unique_id
            # is the account's own address.
            name=f"{DOMAIN} ({config_entry.entry_id})",
            update_interval=timedelta(seconds=self.poll_interval),
        )

        # Drawn once from the entry_id, so it survives restarts and differs
        # between installations. The delay below is a one-shot set by a 429.
        self._jitter_fraction = (
            _stable_fraction(config_entry.entry_id) * POLL_JITTER_FRACTION
        )
        self._rate_limit_delay: float | None = None

        # Device types already reported as left out, so a domain full of them
        # writes one line per type and per load, not one per poll.
        self._reported_ignored_types: set[str] = set()

        # `scan_interval` is passed through only so a 429 can name the
        # interval actually in effect for this entry.
        self.api = api_for_entry(config_entry.data, scan_interval=self.poll_interval)

        # Filled at setup, then only for a type first polled later: a schema
        # describes a product, not a reading. It can be empty, so every read
        # goes through `.get`.
        self.schemas: dict[str, dict[str, MeasureSpec]] = {}

        # Set by a schema that failed to load after setup: no request before
        # then, and one WARNING for each run of failures.
        self._schema_retry_at: datetime | None = None
        self._schema_failure_reported = False

        # Set at setup, once the schemas say which devices measure radon.
        self.radon_stats: RadonStatsCoordinator | None = None

        # Whether the cycle that just ended had an answer from the API: a
        # cycle skipped on a 429 succeeds without one.
        self._api_answered = False

        # A run of 429s writes one WARNING; a poll the API answers ends it.
        self._rate_limit_reported = False

    async def async_load_schemas(
        self, devices: Iterable[RadoffDevice] | None = None
    ) -> None:
        """
        Fetch and cache the measurement schema of each type of `devices`.

        `devices` defaults to the last poll's. Called at setup, after the
        first refresh makes the types known and before the platforms consume
        the result, and again for a type first polled later. One call per
        type, not per device, and only for the supported types the poll
        kept. A supported type the catalogue does not know is not fatal: it
        caches an empty schema and the device's entities are built from
        telemetry alone. Every other failure propagates, so setup is retried
        rather than completed with nameless, unitless entities.
        """
        if devices is None:
            devices = self.data.devices

        for device_type in sorted({device.device_type for device in devices}):
            if device_type in self.schemas:
                continue

            try:
                payload = await self.hass.async_add_executor_job(
                    self.api.get_measures_ranges, device_type
                )
            except APIUnknownDeviceTypeError as err:
                _LOGGER.warning(
                    "Radoff does not recognise device type '%s' (the API "
                    "lists %s): its devices are kept and their entities "
                    "built from telemetry alone, without units or "
                    "qualitative bands. %s",
                    device_type,
                    ", ".join(err.available) or "no valid type",
                    self._scrub(err),
                )
                self.schemas[device_type] = {}
                continue

            self.schemas[device_type] = build_specs(payload, device_type=device_type)
            _LOGGER.debug(
                "Radoff schema for device type '%s': %d measure(s)",
                device_type,
                len(self.schemas[device_type]),
            )

    def _schema_load_due(self, devices: list[RadoffDevice]) -> bool:
        """Return whether this poll brought a type without schema, retry delay past."""
        # The first refresh is setup's, which loads the schemas itself.
        if self.data is None:
            return False
        if (
            self._schema_retry_at is not None
            and dt_util.utcnow() < self._schema_retry_at
        ):
            return False
        return any(device.device_type not in self.schemas for device in devices)

    async def _async_load_schemas_at_runtime(self, devices: list[RadoffDevice]) -> None:
        """
        Load the schema of each type first polled after setup.

        A failure of any kind leaves the type's devices without entities and
        holds every schema request back for `SCHEMA_RETRY_SECONDS`, so a
        type that keeps failing costs one request an hour, not one a poll.
        """
        for device_type in sorted({device.device_type for device in devices}):
            if device_type in self.schemas:
                continue
            try:
                await self.async_load_schemas(
                    device for device in devices if device.device_type == device_type
                )
            except Exception as err:  # noqa: BLE001
                self._schema_retry_at = dt_util.utcnow() + timedelta(
                    seconds=SCHEMA_RETRY_SECONDS
                )
                if not self._schema_failure_reported:
                    self._schema_failure_reported = True
                    _LOGGER.warning(
                        "Radoff could not fetch the measurement schema of "
                        "device type '%s': its devices are added once it "
                        "loads, next attempt in about an hour: %s",
                        device_type,
                        self._scrub(err),
                    )
                return
            self._schema_failure_reported = False
        self._schema_retry_at = None

    def _failed_cycle(self, what: str, key: str, err: Exception) -> UpdateFailed:
        """Log one failed cycle at DEBUG, and return the exception to raise."""
        # The traceback quotes the request URL, domain included, so it stays
        # at DEBUG; the scrubbed text travels in the `UpdateFailed`.
        text = self._scrub(err)
        _LOGGER.debug("%s: %s", what, text, exc_info=err)
        return UpdateFailed(**translated(key, error=text))

    def _timed_out_cycle(self, timeout_seconds: float) -> UpdateFailed:
        """Log one cycle that ran past its budget, and return the exception to raise."""
        _LOGGER.debug(
            "Radoff update cycle exceeded its %.1fs budget "
            "(%.0f%% of the %.1fs update_interval); aborting this cycle",
            timeout_seconds,
            UPDATE_TIMEOUT_FACTOR * 100,
            self._interval.total_seconds(),
        )
        return UpdateFailed(
            **translated("update_timeout", seconds=f"{timeout_seconds:.1f}")
        )

    def _scrub(self, err: BaseException) -> str:
        """Return an exception's text with this entry's own identifiers held back."""
        return scrub(str(err), self.domain_prefix, self.username, self._api_key)

    @property
    def _interval(self) -> timedelta:
        """Return `update_interval`, which this coordinator always sets."""
        # Optional in Home Assistant for coordinators that never poll; this one
        # sets it at init, and `_schedule_refresh` only swaps it for a cycle.
        return cast("timedelta", self.update_interval)

    @property
    def poll_jitter(self) -> timedelta:
        """
        Return this entry's fixed offset between one poll and the next.

        A constant share of `update_interval`, so it follows an interval
        changed from the options flow. Applied to every period rather than
        once at startup, since a shared restart would otherwise re-align
        every installation that went through it.
        """
        return self._interval * self._jitter_fraction

    def _schedule_refresh(self) -> None:
        """
        Schedule the next cycle, honouring jitter and any pending 429.

        Swaps in the delay this one cycle should use, delegates to Home
        Assistant's own scheduling, and restores the nominal interval: the
        timeout budget and the jitter share are derived from it and must not
        move because one cycle was rate limited. A pending backoff only ever
        lengthens the wait - honouring a 5s backoff literally would poll a
        rate-limited backend harder than a healthy one.
        """
        if self.update_interval is None:
            super()._schedule_refresh()
            return

        backoff = self._rate_limit_delay
        self._rate_limit_delay = None

        nominal = self.update_interval
        delay = nominal + self.poll_jitter
        if backoff is not None:
            delay = max(delay, timedelta(seconds=backoff))

        self.update_interval = delay
        try:
            super()._schedule_refresh()
        finally:
            self.update_interval = nominal

    def _skip_cycle_for_rate_limit(self, err: APIRateLimitError) -> RadoffData:
        """
        Skip a cycle the API asked us to skip, keeping the entities alive.

        Returns the previous cycle's data rather than raising `UpdateFailed`:
        a 429 is about a quota shared with other clients and says nothing
        about the devices, which are still emitting. The backoff is honoured
        as a floor, so a streak of them backs this integration off instead of
        polling through it. A cycle that fails outright still takes every
        entity unavailable, which is the honest "we do not know".
        """
        if self.data is None:
            # No previous cycle to return, so a 429 has to fail here: setup
            # is retried with its own backoff, which Home Assistant logs.
            _LOGGER.debug(
                "Radoff asked to back off on the first poll of this entry; "
                "setup will be retried: %s",
                self._scrub(err),
            )
            raise UpdateFailed(
                **translated("rate_limited", error=self._scrub(err))
            ) from err

        self._rate_limit_delay = err.retry_after
        # One WARNING per run of 429s: the user hears of the first, and the
        # rest of the run costs a line each only at DEBUG.
        level = logging.DEBUG if self._rate_limit_reported else logging.WARNING
        self._rate_limit_reported = True
        _LOGGER.log(
            level,
            "Radoff asked to back off; this cycle is skipped, entities keep "
            "the previous poll's readings and the next attempt waits at "
            "least ~%.1fs. Further rate limits are logged at debug level "
            "until a poll succeeds: %s",
            err.retry_after,
            self._scrub(err),
        )
        return self.data

    def _async_raise_domain_access_issue(self) -> None:
        """Raise the 403 repair for this entry."""
        if self.config_entry is not None:
            async_create_domain_access_denied_issue(self.hass, self.config_entry)

    async def _async_update_data(self) -> RadoffData:  # noqa: PLR0912
        """
        Fetch data from API endpoint.

        One flat `try`/`except` chain, one clause per failure this
        integration reacts to differently; the length is the exhaustiveness.
        Authentication happens lazily inside `get_devices()`.

        The wall-clock budget bounds how long this coordinator *waits*, not
        the blocking HTTP call itself: the fetch runs in the executor, so a
        hung request keeps its thread until its own per-request timeout
        fires.
        """
        _LOGGER.debug("Radoff _async_update_data starting")
        timeout_seconds = self._interval.total_seconds() * UPDATE_TIMEOUT_FACTOR

        try:
            async with asyncio.timeout(timeout_seconds):
                devices = await self.hass.async_add_executor_job(self.api.get_devices)

        except TimeoutError as err:
            raise self._timed_out_cycle(timeout_seconds) from err

        except AuthChallengeRequiredError as err:
            # On an already-configured account this means the credentials no
            # longer authenticate; re-auth then aborts with a clear reason.
            _LOGGER.warning(
                "Radoff now requires a challenge this integration cannot "
                "complete (%s), starting re-auth: %s",
                err.challenge_name,
                self._scrub(err),
            )
            raise ConfigEntryAuthFailed(
                **translated("auth_challenge_required", error=self._scrub(err))
            ) from err

        except AuthInvalidError as err:
            # No traceback: an expected end-user situation, not a bug.
            # Raising stops the refresh until re-auth completes.
            _LOGGER.warning(
                "Radoff credentials are no longer valid, starting re-auth: %s",
                self._scrub(err),
            )
            raise ConfigEntryAuthFailed(
                **translated("auth_invalid", error=self._scrub(err))
            ) from err

        except AuthExpiredError as err:
            # The session is invalid but the credentials are not proven wrong,
            # so only a rejected refresh later becomes `AuthInvalidError`.
            _LOGGER.debug("Radoff authentication token expired, will retry: %s", err)
            raise UpdateFailed(
                **translated("auth_expired", error=self._scrub(err))
            ) from err

        except AuthUnavailableError as err:
            # Says nothing about whether the credentials are still correct,
            # so it must never open the re-auth flow.
            _LOGGER.debug(
                "Radoff authentication service temporarily unavailable, will retry: %s",
                err,
            )
            raise UpdateFailed(
                **translated("auth_unavailable", error=self._scrub(err))
            ) from err

        except APIDomainAccessError as err:
            # Stops the entry rather than failing a poll for ever, and not as
            # an auth failure: the credentials are valid, the domain is not.
            _LOGGER.warning(
                "Radoff denied access to the configured domain, "
                "reconfiguration needed: %s",
                self._scrub(err),
            )
            self._async_raise_domain_access_issue()
            raise ConfigEntryError(
                self._scrub(err),
                translation_domain=DOMAIN,
                translation_key=ERROR_DOMAIN_ACCESS_DENIED,
            ) from err

        except APIRateLimitError as err:
            # A rate-limited cycle is skipped, not failed: the only clause
            # here that does not end in a raise.
            return self._skip_cycle_for_rate_limit(err)

        except APIKeyNotReadyError as err:
            # Transient by contract: a user's first key activates within a
            # minute or so. Only a refusal that lasts raises a repair.
            _LOGGER.debug(
                "Radoff API key not active yet, will retry: %s", self._scrub(err)
            )
            if self.config_entry is not None:
                async_note_api_key_not_ready(self.hass, self.config_entry)
            raise UpdateFailed(
                **translated("api_key_not_ready", error=self._scrub(err))
            ) from err

        except APIServerError as err:
            # A 5xx: the API itself is down, which says nothing about the
            # credentials.
            failure = self._failed_cycle("Server error", "server_error", err)
            raise failure from err

        except APIAuthError as err:
            # The catch-all, for a status nobody has characterised yet. One
            # call per cycle means one failure costs the whole cycle.
            failure = self._failed_cycle("Authentication error", "auth_error", err)
            raise failure from err

        except requests.exceptions.Timeout as err:
            failure = self._failed_cycle(
                f"Request timeout after {self.api.DEFAULT_TIMEOUT} seconds",
                "request_timeout",
                err,
            )
            raise failure from err

        except requests.exceptions.ConnectionError as err:
            failure = self._failed_cycle("Connection error", "connection_error", err)
            raise failure from err

        except Exception as err:
            failure = self._failed_cycle("Unexpected error", "unexpected_error", err)
            raise failure from err

        else:
            return await self._async_completed_cycle(devices)

    async def _async_completed_cycle(self, devices: list[RadoffDevice]) -> RadoffData:
        """
        Turn a successful poll into this cycle's data, loading new types' schemas first.

        The schema request runs outside the cycle's budget, bounded by its own
        timeout, and a failure there waits for the retry instead of failing
        the poll. A poll with no type left to load ends the run of WARNINGs
        but not the retry delay: a type that left and fails again is reported
        again, and is not asked for before its delay runs out.
        """
        if self._schema_load_due(devices):
            await self._async_load_schemas_at_runtime(devices)
        elif all(device.device_type in self.schemas for device in devices):
            self._schema_failure_reported = False
        return self._completed_cycle(devices)

    @callback
    def _async_refresh_finished(self) -> None:
        """Recompute the radon stats in the background after a poll the API answered."""
        answered, self._api_answered = self._api_answered, False
        if answered and self.radon_stats is not None and self.config_entry is not None:
            # Not eager: the listeners run after this hook, and a returning
            # device's radon sensor must be in the registry before the read.
            self.config_entry.async_create_background_task(
                self.hass,
                self.radon_stats.async_refresh(),
                name=f"{DOMAIN} radon statistics ({self.config_entry.entry_id})",
                eager_start=False,
            )

    def _completed_cycle(self, devices: list[RadoffDevice]) -> RadoffData:
        """
        Turn a successful poll into this cycle's data.

        What the client left out for its type is copied here, once the whole
        list has arrived, so nothing else ever reads it half-built. The
        unsupported-devices repair is brought up to date only when that set
        changed, since the registry scan is not worth a poll.
        """
        self._api_answered = True
        self._rate_limit_reported = False
        ignored_devices = dict(self.api.ignored_devices)

        _LOGGER.debug(
            "Radoff poll finished: %d device(s), %d of them without "
            "telemetry this cycle, %d left out for their type",
            len(devices),
            sum(1 for device in devices if device.stale),
            len(ignored_devices),
        )

        self._report_ignored_types(ignored_devices)
        self._sync_firmware_versions(devices)
        if self.config_entry is not None:
            async_forget_api_key_not_ready(self.hass, self.config_entry)
        changed = (
            self.data is None
            or ignored_devices.keys() != self.data.ignored_devices.keys()
        )
        if changed and self.config_entry is not None:
            async_sync_unsupported_devices_issue(
                self.hass, self.config_entry, ignored_devices
            )

        return RadoffData(
            controller_name=self.api.controller_name,
            devices=devices,
            generate_index=self.generate_index,
            ignored_devices=ignored_devices,
        )

    def _sync_firmware_versions(self, devices: list[RadoffDevice]) -> None:
        """
        Bring the registered `sw_version` of each known device up to the poll's.

        A device card is written once, when its first entity is created, so a
        firmware update would otherwise never show. A poll without a firmware
        version leaves the registered one alone.
        """
        if self.config_entry is None:
            return

        registry = dr.async_get(self.hass)
        for device in devices:
            if device.firmware_version is None:
                continue
            entry = registry.async_get_device_by_identifier(
                (DOMAIN, device.serial_number), self.config_entry.entry_id
            )
            if entry is not None and entry.sw_version != device.firmware_version:
                registry.async_update_device(
                    entry.id, sw_version=device.firmware_version
                )

    def _report_ignored_types(self, ignored_devices: dict[str, str]) -> None:
        """
        Name each device type left out, the first time a poll meets it.

        INFO rather than WARNING: nothing here is for the user to fix, but it
        is what they will look for when a device does not show up. The type
        alone - it names a product, not anyone's device.
        """
        for device_type in sorted(set(ignored_devices.values())):
            if device_type in self._reported_ignored_types:
                continue
            self._reported_ignored_types.add(device_type)
            _LOGGER.info(
                "Radoff devices %s are not supported by this integration, "
                "which handles Now+ and Sense only: they are left out",
                f"of type '{device_type}'" if device_type else "with no type",
            )

    @property
    def building_names(self) -> frozenset[str]:
        """Return the distinct, non-empty building names of the last poll's devices."""
        return frozenset(
            device.building_name for device in self.data.devices if device.building_name
        )

    def ready_devices(self) -> list[RadoffDevice]:
        """Return the last poll's devices whose type has its schema loaded."""
        return [
            device for device in self.data.devices if device.device_type in self.schemas
        ]

    def get_device_by_serial(self, serial_number: str) -> RadoffDevice | None:
        """Return the device with this serial in the current poll, or None."""
        for device in self.data.devices:
            if device.serial_number == serial_number:
                return device
        return None


class RadonStatsCoordinator(DataUpdateCoordinator[dict[str, RadonStats]]):
    """Read, per radon-measuring device, its averages and 24-hour peak."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RadoffConfigEntry,
        main: RadoffCoordinator,
    ) -> None:
        """Initialize the coordinator for the devices `main` polls."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} radon statistics ({config_entry.entry_id})",
            # No schedule of its own: every poll the API answers starts one.
            update_interval=None,
        )
        self._main = main
        # Serial -> reference level, in Bq/m³.
        self.reference_levels: dict[str, int] = {}

    def set_reference_level(self, serial: str, level: int) -> None:
        """Hold the device `serial` to `level` and notify the listeners."""
        self.reference_levels[serial] = level
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, RadonStats]:
        """Compute the stats of each radon-measuring device from its radon sensor."""
        if RECORDER_DOMAIN not in self.hass.config.components:
            _LOGGER.debug("Radon statistics skipped: the recorder is not loaded")
            return {}

        registry = er.async_get(self.hass)
        now = dt_util.utcnow()
        result: dict[str, RadonStats] = {}
        for device in self._main.ready_devices():
            if RADON_FIELD not in self._main.schemas[device.device_type]:
                continue
            serial = device.serial_number
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}-{serial}-{RADON_FIELD}"
            )
            if entity_id is None:
                _LOGGER.debug(
                    "Radon statistics skipped for %s: no radon sensor in the registry",
                    short_serial(serial),
                )
                continue
            rows = []
            # A disabled or unrecorded sensor gets no stats, whatever history
            # it left in the database.
            entry = registry.async_get(entity_id)
            if (
                entry is not None
                and entry.disabled_by is None
                and is_entity_recorded(self.hass, entity_id)
            ):
                rows = await self._async_read_hours(entity_id, now - WINDOW_ANNUAL)
            result[serial] = compute_radon_stats(rows, now)
        return result

    async def _async_read_hours(
        self, entity_id: str, start: datetime
    ) -> list[HourlyRadon]:
        """Read the hourly mean and max of `entity_id` from `start` on, in Bq/m³."""
        # The units are forced: a radon sensor shown in pCi/L returns its
        # statistics in pCi/L otherwise.
        try:
            statistics = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                start,
                None,
                {entity_id},
                "hour",
                {RadiationConcentrationConverter.UNIT_CLASS: "Bq/m³"},
                {"mean", "max"},
            )
        except SQLAlchemyError as err:
            # SQLAlchemy's text can quote the statement, so it stays in the
            # traceback and out of the message.
            raise UpdateFailed(**translated("recorder_unreadable")) from err
        return hourly_rows(statistics.get(entity_id, []))
