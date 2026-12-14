"""Constants for the radoff integration."""

import json
import logging
from pathlib import Path
from typing import Any, NamedTuple

_LOGGER = logging.getLogger(__name__)

DOMAIN = "radoff"
CONF_POOL_ID = "pool_id"
CONF_POOL_REGION = "pool_region"

# Default poll interval, in seconds: the five installations an account can
# have use about 1,440 of its 3,000 daily requests together.
DEFAULT_SCAN_INTERVAL = 300

# Floor for the poll interval, set by the device cadence rather than by any
# rate limit: a device emits one message per minute, radon every five.
MIN_SCAN_INTERVAL = 60

# Ceiling for the poll interval, so the form cannot be set to once a day.
MAX_SCAN_INTERVAL = 3600

CONF_INDEX = "generate_index"

# The only device types that become devices and entities; every other type,
# a missing one included, is left out before anything is built from it.
SUPPORTED_DEVICE_TYPES = frozenset({"nowplus", "sense"})

# Product name shown on a device's card, by the type the API reports; a type
# missing here is shown as the API wrote it.
MODEL_NAMES = {"nowplus": "Now+", "sense": "Sense"}

# Where a device's card links to.
CONFIGURATION_URL = "https://radoff.life/"

# The room and building the backend gives a device that was never assigned to
# one: they name nothing, so they become no area and no area prefix.
DEFAULT_ROOM_NAMES = frozenset({"Unassigned"})
DEFAULT_BUILDING_NAMES = frozenset({"Unassigned"})

# Current config entry version, and the single place it is written down. A
# major bump: an entry holding only an API key must not load on a version
# that reads a password. The minor enables the AQI entities a minor-1 entry
# holds disabled by the integration.
CONFIG_ENTRY_VERSION = 4
CONFIG_ENTRY_MINOR_VERSION = 2

# How an entry authenticates: a personal access token of the public layer,
# or the account's password on arch 2.0.
CONF_AUTH_MODE = "auth_mode"
AUTH_MODE_API_KEY = "api_key"
AUTH_MODE_PASSWORD = "password"  # noqa: S105

# The tenant domain persisted on a config entry: a human-readable prefix,
# passed as a query parameter on every domain-scoped call.
CONF_DOMAIN_PREFIX = "domain_prefix"

# Base URL of production: the single place a host is written down. The API
# version lives in the hostname.
DEFAULT_BASE_URL = "https://v2.api.iot.radoff.life"

# The hosts that serve the public layer. Known per release rather than probed:
# without the layer, its path reaches another API that answers 403, and a
# network error during setup must never decide how an entry authenticates.
PUBLIC_API_HOSTS = frozenset({DEFAULT_BASE_URL})

# HTTP 429 backoff, capped at one poll interval. A `Retry-After`, sent only
# when an account's daily quota is spent, is honoured above the cap.
RATE_LIMIT_BACKOFF_START = 5
RATE_LIMIT_BACKOFF_MAX = 300

# Fraction of the backoff drawn at random and subtracted, so installations
# hitting the same 429 do not come back in lockstep.
RATE_LIMIT_BACKOFF_JITTER = 0.25

# Fraction of the poll interval drawn once per entry and added to every
# cycle. One-sided: subtracting would breach the floor above.
POLL_JITTER_FRACTION = 0.10

# Repair for an entry with no usable domain: it does not know which domain to
# poll, and only the user can settle it.
ISSUE_MISSING_DOMAIN_PREFIX = "missing_domain_prefix"

# Repair for an entry the API answers 403 on. Same fix flow, distinct id so
# the wording can say access was lost rather than never granted.
ISSUE_DOMAIN_ACCESS_DENIED = "domain_access_denied"

# Repair for an entry whose registry still holds devices of a type this
# integration no longer supports: they are kept until the user removes them.
ISSUE_UNSUPPORTED_DEVICES = "unsupported_devices"

# Repair offering a password entry the move to an API key, so the password
# no longer has to be kept.
ISSUE_SWITCH_TO_API_KEY = "switch_to_api_key"

# Repair for a key the public layer has kept refusing as not yet active.
ISSUE_API_KEY_NOT_READY = "api_key_not_ready"

# How long a key may be refused as not yet active before that repair is
# raised: activation normally takes under a minute.
API_KEY_NOT_READY_GRACE_SECONDS = 30 * 60

# Wait before asking again for the schema of a device type that failed to
# load after setup: its devices have no entities until it does.
SCHEMA_RETRY_SECONDS = 3600

# The schema field of a radon reading: only devices whose type declares it get
# the radon averages, the peak and a reference level.
RADON_FIELD = "radon_bqm3"

# Hours with data before the annual average is compared with the reference
# level: thirty days.
RADON_MIN_HOURS_FOR_VERDICT = 720

# Reference levels a Sense can be held to, in Bq/m³: 300 for existing homes,
# 200 for those built from 2025, 100 as recommended by the WHO.
RADON_REFERENCE_LEVELS = (100, 200, 300)
RADON_DEFAULT_REFERENCE_LEVEL = 300

# Translation key of the setup error raised on that same 403. Not an auth
# failure: the credentials are valid, so asking for the password is a dead end.
ERROR_DOMAIN_ACCESS_DENIED = "domain_access_denied"

# Fraction of `update_interval` budgeted for one update cycle: a backstop
# against a hung cycle overlapping the next, not a per-request timeout.
UPDATE_TIMEOUT_FACTOR = 0.8

# The fields this integration holds back, in three layers because they do not
# carry the same risk. One declaration with three readers: the diagnostics
# redaction, the level a log point is allowed to write at, and the scrubber
# in `redact.py`. A field added here is a field whose log points are reviewed
# in the same change.

# Credentials. They leave the process nowhere: not in the diagnostics dump,
# not in a log record, not at DEBUG.
SECRETS = frozenset(
    {
        "password",
        "api_key",
        "IdToken",
        "AccessToken",
        "RefreshToken",
    }
)

# They name a person. Redacted in the dump and kept out of the log at every
# level, DEBUG included: `entry_id` already tells two entries apart without
# naming whoever owns them. A config entry's own `unique_id` is the
# normalised username, which is why the key is here.
PERSONAL = frozenset(
    {
        "username",
        "unique_id",
        "title",
        "sub",
        "installation_id",
    }
)

# They name an organisation or one physical device. Redacted in the dump, and
# written to the log at DEBUG only, which is a level a user turns on
# deliberately. An entity's `unique_id` carries the serial, so it falls under
# this rule by its value while its key sits in `PERSONAL`.
TENANT = frozenset(
    {
        "domain_prefix",
        "domain_id",
        "serial",
        "serial_number",
        "device_id",
    }
)

# AWS Cognito pool and app client of production. Not secrets: a public app
# client is distributed with every client that talks to it.
DEFAULT_POOL_ID = "eu-west-1_zD4CSIZ6i"
DEFAULT_POOL_REGION = "eu-west-1"
DEFAULT_CLIENT_ID = "61ckd0c4qoq0ov7mmphrj7kstj"  # gitleaks:allow


class Environment(NamedTuple):
    """API host, Cognito pool and app client a client talks to."""

    base_url: str
    pool_id: str
    pool_region: str
    client_id: str

    @property
    def public_api(self) -> bool:
        """Return whether this host serves the public layer."""
        return self.base_url in PUBLIC_API_HOSTS


def environment() -> Environment:
    """Return the production environment."""
    return Environment(
        DEFAULT_BASE_URL, DEFAULT_POOL_ID, DEFAULT_POOL_REGION, DEFAULT_CLIENT_ID
    )


def translated(key: str, **placeholders: str) -> dict[str, Any]:
    """Return the keyword arguments that give an exception a translated message."""
    return {
        "translation_domain": DOMAIN,
        "translation_key": key,
        "translation_placeholders": placeholders,
    }


def _load_manifest() -> dict[str, str]:
    """Read `manifest.json` next to this file, falling back to an empty dict."""
    manifest_path = Path(__file__).with_name("manifest.json")
    try:
        manifest: dict[str, str] = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        _LOGGER.warning("Unable to read manifest.json to build the User-Agent")
        return {}
    return manifest


_MANIFEST = _load_manifest()

# Read from manifest.json so they cannot drift from what HACS and Home
# Assistant report for this integration.
INTEGRATION_VERSION = _MANIFEST.get("version", "0.0.0")
INTEGRATION_DOCUMENTATION_URL = _MANIFEST.get(
    "documentation", "https://github.com/radoff-life/Radoff-OfficialHA"
)

# Identifies this integration's traffic instead of impersonating the app.
USER_AGENT = (
    f"HomeAssistant-Radoff/{INTEGRATION_VERSION} (+{INTEGRATION_DOCUMENTATION_URL})"
)
