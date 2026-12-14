"""Class which represent the Radoff API."""

import logging
import random
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import HeaderParsingError
from urllib3.util import Retry

from ..const import (
    AUTH_MODE_API_KEY,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    DEFAULT_SCAN_INTERVAL,
    PUBLIC_API_HOSTS,
    RATE_LIMIT_BACKOFF_JITTER,
    RATE_LIMIT_BACKOFF_MAX,
    RATE_LIMIT_BACKOFF_START,
    SUPPORTED_DEVICE_TYPES,
    USER_AGENT,
    environment,
)
from ..redact import scrub, short_serial
from .auth import ApiKeyCredential, AuthExpiredError, AuthInvalidError, CognitoSession
from .exceptions import (
    APIAuthError,
    APIConnectionError,
    APIDeviceNotFoundError,
    APIDomainAccessError,
    APIKeyLimitError,
    APIKeyNotReadyError,
    APIRateLimitError,
    APIServerError,
    APIUnknownDeviceTypeError,
    DomainNotFoundError,
)
from .models import (
    KNOWN_CONNECTION_STATUSES,
    ConnectionState,
    RadoffDevice,
    Reading,
    classify_connection_status,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

_LOGGER = logging.getLogger(__name__)

# API paths, the version being in the hostname. The token is accepted on
# `/data/*` and `/analytics/*` only, and a missing route answers 403, not 404.
DISCOVERY_PATH = "/data/user/me/domains"
DEVICES_PATH = "/data/devices"

# The per-device-type measurement schema. Not domain-scoped: a schema
# describes a product, not a customer's estate.
MEASURES_RANGES_PATH = "/analytics/measures-ranges"

# The public layer: the same three reads under a base path of the same host,
# authenticated with a personal access token, plus the key endpoints.
PUBLIC_PREFIX = "/public/v1"
PUBLIC_DISCOVERY_PATH = f"{PUBLIC_PREFIX}/user/me/domains"
PUBLIC_DEVICES_PATH = f"{PUBLIC_PREFIX}/devices"
PUBLIC_MEASURES_RANGES_PATH = f"{PUBLIC_PREFIX}/measures-ranges"
KEYS_PATH = f"{PUBLIC_PREFIX}/keys"
REVOKE_SELF_PATH = f"{PUBLIC_PREFIX}/keys/self"

# What a key is labelled with in the account's key list.
API_KEY_LABEL = "Home Assistant"

# Largest page of the public domain list.
DOMAINS_PAGE_SIZE = 100

# The public layer's `error` for a device type its catalogue does not hold.
UNKNOWN_DEVICE_TYPE_ERROR = "Device type not found"

# Short on purpose: revoking runs while the user waits for a removal.
REVOKE_TIMEOUT = (5, 10)

# Deliberately large: the quota counts requests, not bytes. A silent cap
# costs one extra request, never a missing device.
DEVICES_PAGE_SIZE = 200

# Hard stop on the pagination loop: reaching 5000 devices means the backend is
# answering with a `pagination` block that never terminates.
MAX_DEVICE_PAGES = 25

# Keys of the `telemetry` block that are not measurements: the block's own
# instant, and the device type repeated inside it.
_TELEMETRY_NON_MEASURE_KEYS = frozenset({"timestamp", "device_type"})

# The hosts whose urllib3 warnings are logged at DEBUG only: a connection
# retry and a malformed response header quote the query, where the domain is.
_RADOFF_HOSTS = frozenset(urlsplit(url).hostname for url in PUBLIC_API_HOSTS)

# The loggers urllib3 writes those two warnings on.
_URLLIB3_LOGGERS = ("urllib3.connectionpool", "urllib3.connection")

# The attribute urllib3 sets on a retry warning, naming the host retried.
_URLLIB3_RETRY_ATTRIBUTE = "__urllib3-retry-warning"

# A numeric timestamp above this (~year 2100 expressed in seconds) is treated
# as milliseconds instead of seconds.
_EPOCH_MS_THRESHOLD = 4_102_444_800


def _safe_url(url: str) -> str:
    """Return `url` without its query string or fragment, safe to log."""
    return urlsplit(url)._replace(query="", fragment="").geturl()


def _retry_after(response: requests.Response) -> float | None:
    """Return a `Retry-After` given in seconds, or None."""
    try:
        return float(response.headers["Retry-After"])
    except KeyError, ValueError:
        return None


def _get_request_id(response: requests.Response) -> str | None:
    """Return a backend request id from the response headers, if present."""
    for header in ("x-amzn-requestid", "x-request-id", "x-amz-request-id"):
        value = response.headers.get(header)
        if value:
            return value
    return None


def _error_body(response: requests.Response) -> dict[str, Any]:
    """
    Return the parsed error body of a non-200 response, or `{}`.

    The error body is not uniform across the API - at least three shapes
    exist - so a missing, empty or non-JSON body must never turn a
    classifiable HTTP status into a parse error.
    """
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_detail(body: dict[str, Any]) -> str | None:
    """Return the backend's own error text from a parsed error body, if any."""
    for key in ("error", "message"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parse_timestamp(raw: Any) -> datetime | None:
    """
    Best-effort parse of a single raw value as a timestamp.

    Accepts an ISO-8601 string or a Unix epoch in seconds or milliseconds;
    anything unparseable returns `None` rather than failing the whole poll.
    UTC is assumed when no offset is given, because the API spells its two
    timestamps differently and only one of them carries a "Z".
    """
    try:
        if isinstance(raw, bool):
            # bool is an int subclass; never a plausible timestamp.
            return None
        if isinstance(raw, int | float):
            seconds = raw / 1000 if raw > _EPOCH_MS_THRESHOLD else raw
            return datetime.fromtimestamp(seconds, tz=UTC)
        if isinstance(raw, str):
            # `fromisoformat` accepts a trailing "Z" natively since 3.11.
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed
    except ValueError, TypeError, OSError, OverflowError:
        _LOGGER.debug("Unable to parse %r as a timestamp", raw)
    return None


def _build_readings(
    telemetry: dict[str, Any], serial_number: str
) -> tuple[dict[str, Reading], datetime | None]:
    """
    Turn one flat `telemetry` block into readings keyed by field name.

    Every numeric field is read, not only the ones that become entities, so a
    field the backend starts sending reaches diagnostics straight away.
    `bool` is excluded before the numeric check, being an `int` subclass.
    """
    measured_at = _parse_timestamp(telemetry.get("timestamp"))
    readings: dict[str, Reading] = {}
    skipped: list[str] = []

    for name, value in telemetry.items():
        if name in _TELEMETRY_NON_MEASURE_KEYS:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            skipped.append(name)
            continue
        readings[name] = Reading(name=name, value=value, measured_at=measured_at)

    # Metadata only: field names and counts, never a value or the raw payload.
    if skipped:
        _LOGGER.debug(
            "Device %s: ignored %d non-numeric telemetry field(s): %s",
            short_serial(serial_number),
            len(skipped),
            sorted(skipped),
        )

    return readings, measured_at


def _urllib3_warning_host(record: logging.LogRecord) -> str | None:
    """Return the host a retry or a malformed header warning of urllib3 is about."""
    retry = getattr(record, _URLLIB3_RETRY_ATTRIBUTE, None)
    if isinstance(retry, dict):
        return retry.get("host")

    # The header warning carries the parsing error, and the URL it rebuilds
    # from the connection as its first argument.
    error = record.exc_info[1] if record.exc_info else None
    args = record.args
    if (
        isinstance(error, HeaderParsingError)
        and isinstance(args, tuple)
        and args
        and isinstance(args[0], str)
    ):
        # A filter that raises breaks every log line of the process.
        try:
            return urlsplit(args[0]).hostname
        except ValueError:
            return None
    return None


class _Urllib3TowardsRadoffAtDebug(logging.Filter):
    """Move urllib3's retry and malformed header warnings about Radoff to DEBUG here."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Let a record through, unless it is one of those warnings to rewrite."""
        if _urllib3_warning_host(record) not in _RADOFF_HOSTS:
            return True
        _LOGGER.debug("%s", record.getMessage())
        return False


_URLLIB3_AT_DEBUG = _Urllib3TowardsRadoffAtDebug()


class API:
    """Client of arch 2.0, authenticated by the account's Cognito login."""

    DEFAULT_TIMEOUT = (10, 30)

    discovery_path = DISCOVERY_PATH
    devices_path = DEVICES_PATH
    measures_ranges_path = MEASURES_RANGES_PATH

    def __init__(  # noqa: PLR0913
        self,
        username: str,
        password: str,
        *,
        client_id: str | None = None,
        pool_id: str | None = None,
        pool_region: str | None = None,
        domain_prefix: str = "",
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        base_url: str | None = None,
    ) -> None:
        """
        Initialise.

        `base_url`, `client_id`, `pool_id` and `pool_region` default to the
        environment `environment()` resolves: internal infrastructure, not
        per-user secrets, overridable in tests. `domain_prefix` is the tenant
        domain chosen for this account and is used as-is; no discovery
        happens here.
        `scan_interval` schedules nothing here - it is reported in the HTTP 429
        branch so the error can name the interval actually in effect.
        """
        env = environment()
        self._setup(domain_prefix, scan_interval, base_url or env.base_url)
        self._session: CognitoSession | ApiKeyCredential = CognitoSession(
            username=username,
            password=password,
            client_id=client_id or env.client_id,
            pool_id=pool_id or env.pool_id,
            pool_region=pool_region or env.pool_region,
        )

    def _setup(self, domain_prefix: str, scan_interval: int, base_url: str) -> None:
        """Set the state both transports share."""
        self.domain_prefix: str = domain_prefix
        self.scan_interval = scan_interval
        self.base_url = base_url.rstrip("/")

        # Consecutive 429s, i.e. the exponent of the backoff. The first
        # successful response resets it.
        self._consecutive_rate_limits = 0

        # `connection_status` values already warned about, so a domain where
        # every device shares a new state warns once, not once per device.
        self._unknown_connection_statuses: set[str] = set()

        # Serials this client has seen, so an error body naming one is
        # scrubbed of it like any other value of ours.
        self._known_serials: set[str] = set()

        # Serial -> type of what the last complete device list left out for
        # its type; a walk that fails on a later page keeps the previous one.
        self.ignored_devices: dict[str, str] = {}

        # Credentials this client holds, hidden from text it did not write.
        self._held_back: tuple[str, ...] = ()

        self.session = self._create_session()

    def _create_session(self) -> requests.Session:
        """Create a requests session."""
        session = requests.Session()

        # 429 is absent from `status_forcelist`: the quota is shared, so
        # retrying at once makes a saturated stage worse. The 5xx entries stay.
        # A `Retry-After` is honoured by this client's own backoff, never by
        # urllib3 sleeping in an executor thread for up to an hour.
        retry_strategy = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "POST"],
            respect_retry_after_header=False,
        )

        adapter = HTTPAdapter(
            pool_connections=1,
            pool_maxsize=2,
            max_retries=retry_strategy,
        )

        # For all URLs starting with https:// use this adapter
        session.mount("https://", adapter)

        # Added once whatever the number of clients, and never removed: a
        # config flow builds clients while no entry is loaded.
        for name in _URLLIB3_LOGGERS:
            logging.getLogger(name).addFilter(_URLLIB3_AT_DEBUG)
        return session

    @property
    def controller_name(self) -> str:
        """Return the name of the controller."""
        return "cloud_poller"

    def connect(self) -> bool:
        """Perform an initial Cognito login and return True on success."""
        self._session.get_bearer()
        return True

    def _scrub(self, text: str | None) -> str | None:
        """Return text this client did not write, with its own identifiers held back."""
        if not text:
            return text
        return scrub(text, self.domain_prefix, *self._held_back, *self._known_serials)

    def _url(self, path: str) -> str:
        """Return the absolute URL of `path` on this client's environment."""
        return f"{self.base_url}{path}"

    def _domain_params(self, **extra: Any) -> dict[str, Any]:
        """
        Return the query params of a domain-scoped request, `domain_prefix` included.

        Refuses to build params without a prefix rather than omitting it:
        `GET /data/devices` without one answers 200 with every device of every
        domain the account can reach, so a missing prefix is a cross-domain
        read, not a narrower query.
        """
        if not self.domain_prefix:
            msg = (
                "Refusing to call a domain-scoped Radoff endpoint without a "
                "domain_prefix: the API would answer with every device of "
                "every domain this account can reach."
            )
            raise DomainNotFoundError(msg)

        return {"domain_prefix": self.domain_prefix, **extra}

    def list_domains(self, bearer_token: str | None = None) -> list[dict[str, Any]]:
        """
        Return every domain the authenticated user has access to, unfiltered.

        The endpoint needs nothing but the bearer token, and an account with
        no domain answers 200 with an empty list. Each entry has the shape
        `{"domain": {"prefix": ..., "name": ...}, "role": ...}` and is handed
        back as-is for the caller to read.

        Called only from the config flow, where every failure has the same
        remedy, so a non-200 stays an `APIConnectionError` instead of going
        through the full taxonomy.
        """
        if bearer_token is None:
            bearer_token = self._session.get_bearer()

        url = self._url(self.discovery_path)
        response = self.session.get(
            url,
            headers=self._get_headers(bearer_token=bearer_token),
            timeout=self.DEFAULT_TIMEOUT,
        )

        if response.status_code != HTTPStatus.OK:
            _LOGGER.error(
                "Failed to get domains: status=%d, url=%s, request_id=%s",
                response.status_code,
                _safe_url(url),
                _get_request_id(response) or "n/a",
            )
            msg = f"Unable to retrieve the domain list (HTTP {response.status_code})."
            raise APIConnectionError(msg)

        domains: list[dict[str, Any]] = response.json().get("domains", [])
        return domains

    def user_sub(self) -> str:
        """Return the Cognito `sub` of this account, logging in if needed."""
        if not isinstance(self._session, CognitoSession):
            msg = "Only a client logged in with Cognito knows its user's sub."
            raise TypeError(msg)
        return self._session.user_sub()

    def mint_api_key(self, installation_id: str) -> str:
        """
        Mint a personal access token of the public layer for one installation.

        Authenticated with this account's Cognito IdToken, renewed here if it
        expired while a form was open. Minting again for the same
        installation revokes the key it held. The token is returned once and
        never logged. Raises `APIKeyLimitError` when the account holds as many
        keys as it may, `APIConnectionError` on any other failure.
        """
        url = self._url(KEYS_PATH)
        try:
            response = self.session.post(
                url,
                headers=self._get_headers(bearer_token=self._session.get_bearer()),
                json={"installation_id": installation_id, "label": API_KEY_LABEL},
                timeout=self.DEFAULT_TIMEOUT,
            )
        except requests.exceptions.RequestException as err:
            msg = "Unable to reach the Radoff API to create an API key."
            raise APIConnectionError(msg) from err

        if response.status_code == HTTPStatus.CREATED:
            token = response.json().get("token")
            if isinstance(token, str) and token:
                _LOGGER.debug("Created a Radoff API key for this installation")
                return token

        _LOGGER.warning(
            "Radoff refused to create an API key: status=%d, request_id=%s",
            response.status_code,
            _get_request_id(response) or "n/a",
        )
        if response.status_code == HTTPStatus.CONFLICT:
            msg = "This Radoff account already holds as many API keys as it may."
            raise APIKeyLimitError(msg)
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            # The next attempt signs in again rather than resend this token.
            self._session.invalidate()
        msg = f"Unable to create a Radoff API key (HTTP {response.status_code})."
        raise APIConnectionError(msg)

    def get_devices(self) -> list[RadoffDevice]:
        """
        Return every device of this domain, telemetry included.

        One request per page, so any error it raises is the whole cycle's and
        nothing is caught here. `seen_serials` drops a device already
        collected: the ordering is stable across pages, so a repeat means the
        list shifted mid-walk and would otherwise yield two entity sets for
        one device.
        """
        devices: list[RadoffDevice] = []
        seen_serials: set[str] = set()
        ignored: dict[str, str] = {}
        page = 1

        while page <= MAX_DEVICE_PAGES:
            payload = self._get_devices_page(page)

            raw_devices = payload.get("devices")
            if not isinstance(raw_devices, list):
                _LOGGER.warning(
                    "Radoff device list page %d carried no `devices` array; "
                    "treating it as empty",
                    page,
                )
                raw_devices = []

            for raw_device in raw_devices:
                if not isinstance(raw_device, dict):
                    continue
                device = self._build_device(raw_device, ignored)
                if device is None or device.serial_number in seen_serials:
                    continue
                seen_serials.add(device.serial_number)
                devices.append(device)

            pagination = payload.get("pagination")
            total_pages = (
                pagination.get("total_pages") if isinstance(pagination, dict) else None
            )
            if not isinstance(total_pages, int) or page >= total_pages:
                break
            page += 1
        else:
            _LOGGER.warning(
                "Radoff device list stopped at the %d-page ceiling; the "
                "response's `pagination.total_pages` never terminated",
                MAX_DEVICE_PAGES,
            )

        _LOGGER.debug(
            "Radoff device list: %d device(s) over %d page(s), "
            "%d of them without telemetry this cycle",
            len(devices),
            min(page, MAX_DEVICE_PAGES),
            sum(1 for device in devices if device.stale),
        )
        self.ignored_devices = ignored
        return devices

    def _get_devices_page(self, page: int) -> dict[str, Any]:
        """Fetch one page of the device list, classified but not interpreted."""
        url = self._url(self.devices_path)
        response = self.session.get(
            url,
            headers=self._get_headers(bearer_token=self._session.get_bearer()),
            params=self._domain_params(page=page, page_size=DEVICES_PAGE_SIZE),
            timeout=self.DEFAULT_TIMEOUT,
        )

        self._check_response_status(response=response, url=url)

        body = response.json()
        return body if isinstance(body, dict) else {}

    def get_measures_ranges(self, device_type: str | None = None) -> dict[str, Any]:
        """
        Return the raw `measures-ranges` schema for one device type.

        One call per type, made once at setup and cached: the schema
        describes a product, and the quota it would otherwise burn is shared
        with Radoff's own apps. Omitting `device_type` merges every type into
        one object, which hides the measures two types disagree about. An
        unknown type raises `APIUnknownDeviceTypeError`. The response is
        returned raw; parsing it belongs to `schema.py`.
        """
        url = self._url(self.measures_ranges_path)
        params = {} if device_type is None else {"device_type": device_type}
        response = self.session.get(
            url,
            headers=self._get_headers(bearer_token=self._session.get_bearer()),
            params=params,
            timeout=self.DEFAULT_TIMEOUT,
        )

        self._check_response_status(response=response, url=url)

        body = response.json()
        if not isinstance(body, dict):
            _LOGGER.warning(
                "Radoff measures-ranges for device type '%s' answered with "
                "%s instead of an object; treating it as an empty schema",
                device_type,
                type(body).__name__,
            )
            return {}
        return body

    def _build_device(
        self, raw_device: dict[str, Any], ignored: dict[str, str]
    ) -> RadoffDevice | None:
        """
        Turn one entry of the device list into a `RadoffDevice`, or skip it.

        `None` means one of two things. A type outside
        `SUPPORTED_DEVICE_TYPES`, a missing one included, leaves the device
        out before its status or telemetry is read, so nothing above DEBUG is
        logged for it; its serial goes into `ignored` with its type, for the
        caller to report. A supported entry with no `serial_number` has no
        identity at all.
        """
        self._log_nested_slave(raw_device)

        raw_type = raw_device.get("type")
        device_type = raw_type if isinstance(raw_type, str) else ""
        serial_number = raw_device.get("serial_number")

        if device_type not in SUPPORTED_DEVICE_TYPES:
            if serial_number:
                self._known_serials.add(serial_number)
                ignored[serial_number] = device_type
            return None

        if not serial_number:
            _LOGGER.warning(
                "Skipping a %s device with no serial_number: the serial is "
                "the only identity a device has",
                device_type,
            )
            return None

        self._known_serials.add(serial_number)
        self._check_connection_status(raw_device, serial_number)

        telemetry = raw_device.get("telemetry")
        if isinstance(telemetry, dict):
            readings, telemetry_timestamp = _build_readings(telemetry, serial_number)
            stale = False
        else:
            # `telemetry: null` is the shape of a device that is not
            # reporting. Not an error, and not offline either.
            readings, telemetry_timestamp = {}, None
            stale = True
            _LOGGER.debug(
                "Device %s carries no telemetry this cycle",
                short_serial(serial_number),
            )

        return RadoffDevice(
            serial_number=serial_number,
            device_type=device_type,
            name=raw_device.get("name") or serial_number,
            readings=readings,
            connection_status=raw_device.get("connection_status"),
            connection_status_updated_at=_parse_timestamp(
                raw_device.get("connection_status_updated_at")
            ),
            status=raw_device.get("status"),
            firmware_version=raw_device.get("firmware_version"),
            room_name=raw_device.get("room_name"),
            room_slug=raw_device.get("room_slug"),
            building_name=raw_device.get("building_name"),
            building_slug=raw_device.get("building_slug"),
            domain_prefix=raw_device.get("domain_prefix"),
            telemetry_timestamp=telemetry_timestamp,
            stale=stale,
        )

    def _check_connection_status(
        self, raw_device: dict[str, Any], serial_number: str
    ) -> None:
        """
        Warn once about a `connection_status` value this client does not know.

        Warned here, where the raw string enters the model, rather than in
        `RadoffEntity.available`: that property is read on every state read of
        every entity. Deduped by value, not by device. The value itself is
        acted on elsewhere - an unrecognised one leaves the entities
        available.
        """
        raw = raw_device.get("connection_status")
        if raw is None:
            # An absent field is not a new state, and the diagnostics dump
            # already shows it.
            _LOGGER.debug(
                "Device %s carries no connection_status this cycle",
                short_serial(serial_number),
            )
            return

        if classify_connection_status(raw) is not ConnectionState.INDETERMINATE:
            return

        if raw in self._unknown_connection_statuses:
            return

        self._unknown_connection_statuses.add(raw)
        # The device type is what says which family of devices this happens
        # on; four digits of serial only tell two lines of one log apart,
        # which at one line per value is all that is needed.
        _LOGGER.warning(
            "Radoff reported connection_status '%s' on a '%s' device (serial "
            "%s), a value this version does not know (it knows %s). The "
            "device's entities are kept available rather than reported "
            "offline; if this value is here to stay it belongs in "
            "KNOWN_CONNECTION_STATUSES",
            raw,
            raw_device.get("type") or "unknown",
            short_serial(serial_number),
            ", ".join(sorted(KNOWN_CONNECTION_STATUSES)),
        )

    @staticmethod
    def _log_nested_slave(raw_device: dict[str, Any]) -> None:
        """Report a device nested under `controller_of_device`, then ignore it."""
        nested = raw_device.get("controller_of_device")
        if not isinstance(nested, dict):
            return

        # Two serials and a domain in one line, and nothing a user could act
        # on: a device this version does not model is read by whoever is
        # debugging the model, at the level they turn on to do it.
        _LOGGER.debug(
            "Device %s controls a nested %s device (%s, domain %s) that this "
            "version does not model: ignored",
            short_serial(raw_device.get("serial_number")),
            nested.get("type") or "unknown",
            short_serial(nested.get("serial_number")),
            nested.get("domain_prefix") or "unknown",
        )

    def _get_headers(self, bearer_token: str) -> dict[str, str]:
        """
        Return the headers every request carries.

        There is no domain header: the domain travels as a query param.
        `USER_AGENT` identifies this integration honestly, which is what lets
        the backend tell its load apart from the mobile app's on a quota the
        two share.
        """
        return {
            "user-agent": USER_AGENT,
            "accept-encoding": "gzip",
            "authorization": "Bearer " + bearer_token,
            "content-type": "application/json",
        }

    def _rate_limit_backoff(self, retry_after: float | None = None) -> float:
        """
        Return the delay, in seconds, to honour after a 429 - and count it.

        Exponential, doubling per consecutive 429 and capped, minus a jitter
        that keeps installations rate-limited by the same stage from
        returning in lockstep. A `Retry-After`, sent only for a spent daily
        quota, is a floor.
        """
        nominal: float = min(
            RATE_LIMIT_BACKOFF_START * 2**self._consecutive_rate_limits,
            RATE_LIMIT_BACKOFF_MAX,
        )
        self._consecutive_rate_limits += 1
        jitter = random.uniform(0, RATE_LIMIT_BACKOFF_JITTER)  # noqa: S311
        return max(nominal * (1 - jitter), retry_after or 0)

    def _check_response_status(
        self, response: requests.Response, url: str = ""
    ) -> bool:
        """
        Classify one response, raising one exception class per HTTP semantic.

        Driven by the status, with the body read only to tell the two shapes
        of 404 apart: the error body is not uniform enough to key a taxonomy
        on.
        """
        if response.status_code == HTTPStatus.OK:
            # Any success clears the 429 streak, so the next rate limit starts
            # its backoff from the floor again.
            self._consecutive_rate_limits = 0
            return True

        safe_url = _safe_url(url or response.url)
        request_id = _get_request_id(response)
        body = _error_body(response)
        # Scrubbed here, once: this text is the backend's and every branch
        # below either logs it or carries it into an exception message.
        detail = self._scrub(self._error_detail(body))

        _LOGGER.debug(
            "API request failed: status=%d, url=%s, request_id=%s, detail=%s",
            response.status_code,
            safe_url,
            request_id or "n/a",
            detail or "n/a",
        )

        if response.status_code == HTTPStatus.UNAUTHORIZED:
            self._raise_unauthorized()

        if response.status_code == HTTPStatus.FORBIDDEN:
            self._raise_forbidden(body, detail)

        if response.status_code == HTTPStatus.NOT_FOUND:
            available = self._unknown_type_listing(body)
            if available is not None:
                msg = (
                    f"Unknown device type (HTTP 404 on {safe_url}): "
                    f"{detail or 'no detail in the response body'}. The API "
                    f"lists these types as valid: {', '.join(available) or 'none'}."
                )
                raise APIUnknownDeviceTypeError(msg, available=available)

            msg = (
                f"Device unknown or without data (HTTP 404 on {safe_url}): "
                f"{detail or 'no detail in the response body'}."
            )
            raise APIDeviceNotFoundError(msg)

        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            # A 429 skips the whole cycle rather than retrying any part of it.
            retry_after = self._rate_limit_backoff(_retry_after(response))
            _LOGGER.debug(
                "Radoff rate limit hit (HTTP 429); backing off %.1fs "
                "(attempt %d in this streak)",
                retry_after,
                self._consecutive_rate_limits,
            )
            msg = (
                f"API rate limit exceeded (HTTP 429); backing off {retry_after:.1f}s. "
                f"The current polling interval "
                f"for this account is {self.scan_interval} seconds; increase it "
                "from the integration's options (Settings > Devices & Services "
                "> Radoff > Configure)."
            )
            raise APIRateLimitError(msg, retry_after=retry_after)

        if response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
            # A degraded backend dependency answers 200 with `null` fields
            # instead, so a 5xx really is the API itself being unavailable.
            msg = (
                f"Radoff API server error (HTTP {response.status_code}). "
                "This is usually temporary - will retry automatically."
            )
            raise APIServerError(msg)

        msg = f"API request failed with HTTP {response.status_code}."
        raise APIAuthError(msg)

    @staticmethod
    def _error_detail(body: dict[str, Any]) -> str | None:
        """Return the backend's own error text from a parsed error body, if any."""
        return _error_detail(body)

    @staticmethod
    def _unknown_type_listing(body: dict[str, Any]) -> list[str] | None:
        """Return the valid types a 404 lists if it is about the type, else None."""
        # `available` appears only on the measures-ranges 404.
        available = body.get("available")
        return available if isinstance(available, list) else None

    def _raise_unauthorized(self) -> None:
        """React to a 401."""
        # A 401 says the session is gone, not that the password is wrong:
        # only the next login can tell, so it must not open re-auth.
        _LOGGER.debug(
            "Authentication token invalid (401) for domain %s, "
            "will reconnect on next request",
            self.domain_prefix,
        )
        self._session.invalidate()
        msg = "Authentication failed (HTTP 401 Unauthorized). Token may be expired."
        raise AuthExpiredError(msg)

    def _raise_forbidden(self, body: dict[str, Any], detail: str | None) -> None:  # noqa: ARG002
        """React to a 403, which on arch 2.0 has one cause: a domain not ours."""
        self._raise_domain_denied(detail)

    def _raise_domain_denied(self, detail: str | None) -> None:
        """Raise the permanent error of a domain this account does not belong to."""
        _LOGGER.error(
            "Radoff refused access to the configured domain (HTTP 403): "
            "%s. The account does not belong to it - this needs a "
            "reconfiguration, not a retry",
            detail or "no detail in the response body",
        )
        # The name is written once, here, and travels no further: this
        # message reaches the user through `ConfigEntryError`, which Home
        # Assistant logs and stores at a level this integration does not
        # choose.
        _LOGGER.debug("The domain refused on this 403 is '%s'", self.domain_prefix)
        msg = (
            "Access to the configured Radoff domain was refused (HTTP "
            "403). This account does not belong to that domain: "
            "reconfigure the integration to select a domain it can reach."
        )
        raise APIDomainAccessError(msg)


class PublicAPI(API):
    """
    Client of the public layer, authenticated by a personal access token.

    Reads the same three resources as arch 2.0 under its own base path.
    Its 403s have several causes, told apart by `error` only: the `message`
    of a gateway error can quote a hash of the `Authorization` header.
    """

    discovery_path = PUBLIC_DISCOVERY_PATH
    devices_path = PUBLIC_DEVICES_PATH
    measures_ranges_path = PUBLIC_MEASURES_RANGES_PATH

    def __init__(
        self,
        api_key: str,
        *,
        domain_prefix: str = "",
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        base_url: str | None = None,
    ) -> None:
        """Initialise. No network call is made: a key needs no login."""
        self._setup(domain_prefix, scan_interval, base_url or environment().base_url)
        self._session = ApiKeyCredential(api_key)
        self._held_back = (api_key,)

    def connect(self) -> bool:
        """Return True: there is no session to open."""
        return True

    def list_domains(self, bearer_token: str | None = None) -> list[dict[str, Any]]:  # noqa: ARG002
        """Return every domain the key's user has access to, every page of them."""
        domains: list[dict[str, Any]] = []
        url = self._url(self.discovery_path)
        page = 1
        while page <= MAX_DEVICE_PAGES:
            response = self.session.get(
                url,
                headers=self._get_headers(bearer_token=self._session.get_bearer()),
                params={"page": page, "page_size": DOMAINS_PAGE_SIZE},
                timeout=self.DEFAULT_TIMEOUT,
            )
            self._check_response_status(response=response, url=url)
            body = response.json()
            found = body.get("domains") if isinstance(body, dict) else None
            domains += found if isinstance(found, list) else []
            pagination = body.get("pagination") if isinstance(body, dict) else None
            total_pages = (
                pagination.get("total_pages") if isinstance(pagination, dict) else None
            )
            if not isinstance(total_pages, int) or page >= total_pages:
                break
            page += 1
        return domains

    def revoke_api_key(self) -> None:
        """Revoke the key this client holds. Raises `APIConnectionError` on failure."""
        url = self._url(REVOKE_SELF_PATH)
        try:
            response = self.session.delete(
                url,
                headers=self._get_headers(bearer_token=self._session.get_bearer()),
                timeout=REVOKE_TIMEOUT,
            )
        except requests.exceptions.RequestException as err:
            msg = "Unable to reach the Radoff API to revoke the API key."
            raise APIConnectionError(msg) from err

        if response.status_code != HTTPStatus.NO_CONTENT:
            msg = f"Unable to revoke the Radoff API key (HTTP {response.status_code})."
            raise APIConnectionError(msg)

    @staticmethod
    def _error_detail(body: dict[str, Any]) -> str | None:
        """Return the `error` of a public error body, never its `message`."""
        value = body.get("error")
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _unknown_type_listing(body: dict[str, Any]) -> list[str] | None:
        """Return `[]` for the unknown-type 404, which lists no valid types."""
        return [] if body.get("error") == UNKNOWN_DEVICE_TYPE_ERROR else None

    def _raise_unauthorized(self) -> None:
        """React to a 401: the key is unknown, revoked, or its user disabled."""
        msg = (
            "The Radoff API key was rejected (HTTP 401): it was revoked, or "
            "the account was disabled. Signing in again creates a new one."
        )
        raise AuthInvalidError(msg)

    def _raise_forbidden(self, body: dict[str, Any], detail: str | None) -> None:
        """React to a 403, whose cause only `error` tells."""
        error = body.get("error")
        if error == "invalid_api_key":
            msg = (
                "The Radoff API key is not usable yet (HTTP 403): a new "
                "account's first key takes up to a few minutes to activate."
            )
            raise APIKeyNotReadyError(msg)

        if error == "waf_blocked":
            retry_after = self._rate_limit_backoff()
            msg = (
                "The Radoff API firewall blocked this request (HTTP 403); "
                f"backing off {retry_after:.1f}s."
            )
            raise APIRateLimitError(msg, retry_after=retry_after)

        if isinstance(error, str) and error.startswith("Forbidden"):
            self._raise_domain_denied(detail)

        msg = (
            "The Radoff API refused the request (HTTP 403, "
            f"{detail or 'no error code'}). This is treated as temporary."
        )
        raise APIAuthError(msg)


def api_for_entry(
    data: Mapping[str, Any], *, scan_interval: int = DEFAULT_SCAN_INTERVAL
) -> API:
    """Return the client of a config entry's `data`, by the way it authenticates."""
    if data.get(CONF_AUTH_MODE) == AUTH_MODE_API_KEY:
        return PublicAPI(
            data["api_key"],
            domain_prefix=data.get(CONF_DOMAIN_PREFIX, ""),
            scan_interval=scan_interval,
        )
    return API(
        username=data["username"],
        password=data["password"],
        domain_prefix=data.get(CONF_DOMAIN_PREFIX, ""),
        scan_interval=scan_interval,
    )
