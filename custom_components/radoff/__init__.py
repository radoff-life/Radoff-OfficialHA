"""The radoff integration."""

from __future__ import annotations

import logging
from collections import Counter
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_API_KEY,
    CONF_CLIENT_ID,
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .api import (
    APIConnectionError,
    APIRateLimitError,
    AuthChallengeRequiredError,
    AuthExpiredError,
    AuthInvalidError,
    PublicAPI,
)
from .const import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_PASSWORD,
    CONF_AUTH_MODE,
    CONF_DOMAIN_PREFIX,
    CONF_INDEX,
    CONF_POOL_ID,
    CONF_POOL_REGION,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ISSUE_MISSING_DOMAIN_PREFIX,
    environment,
    translated,
)
from .coordinator import RadoffCoordinator, RadonStatsCoordinator
from .issues import (
    async_create_missing_domain_prefix_issue,
    async_delete_domain_issues,
    async_forget_api_key_not_ready,
    async_sync_switch_to_api_key_issue,
    async_sync_unsupported_devices_issue,
)
from .redact import scrub

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SENSOR,
]

_LOGGER = logging.getLogger(__name__)

type RadoffConfigEntry = ConfigEntry[RadoffCoordinator]


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """
    Migrate a config entry to the current version, one step after the other.

    Up to version 3, Cognito constants and the legacy domain id are dropped
    from `data`, `generate_index` moves to `options`, and every entity
    identifier is rewritten onto `radoff-{serial}-{measure}`, which is what
    preserves the user's history and is the half that cannot be undone.
    Version 4 records that the entry authenticates with its password; the
    move to an API key is the user's, through a repair or a re-auth.
    Minor 2 enables the air quality entities the entry holds disabled by the
    integration, unless the entry disables new entities; one the user
    disabled stays that way.

    No domain is invented to replace the dropped one: only the API can map
    the old id, and a migration runs at startup where no network call and no
    question to the user are possible. The entry is bumped either way - a
    missing domain is a question waiting for its user, not a failed
    migration, and leaving the version behind would replay this on every
    restart.

    Running it twice writes nothing the second time, which is also what makes
    the re-keying safe to repeat at setup: the version bump and the registry
    rewrite live in two stores with two save delays, so a start interrupted
    between them must not leave entities un-keyed for good.
    """
    _LOGGER.debug(
        "Checking radoff config entry %s for migration (version=%s.%s)",
        config_entry.entry_id,
        config_entry.version,
        config_entry.minor_version,
    )

    if (config_entry.version, config_entry.minor_version) >= (
        CONFIG_ENTRY_VERSION,
        CONFIG_ENTRY_MINOR_VERSION,
    ):
        return True

    if config_entry.version < 3:  # noqa: PLR2004
        _async_migrate_to_v3(hass, config_entry)

    _async_enable_aqi_entities(hass, config_entry)

    hass.config_entries.async_update_entry(
        config_entry,
        data={CONF_AUTH_MODE: AUTH_MODE_PASSWORD, **config_entry.data},
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )

    _LOGGER.debug(
        "Migrated radoff config entry %s to version %d",
        config_entry.entry_id,
        CONFIG_ENTRY_VERSION,
    )

    return True


@callback
def _async_enable_aqi_entities(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Enable the air quality entities the entry holds disabled by the integration."""
    # With the option on, Home Assistant disables new entities the same way.
    if config_entry.pref_disable_new_entities:
        return
    registry = er.async_get(hass)
    aqi_suffixes = ("-aqi_value", f"-aqi_value{_INDEX_SUFFIX}")
    for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if (
            entity.domain == Platform.SENSOR
            and entity.platform == DOMAIN
            and entity.unique_id.endswith(aqi_suffixes)
            and entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        ):
            registry.async_update_entity(entity.entity_id, disabled_by=None)


@callback
def _async_remove_index_entities(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Remove the index entities from the registry while the entry generates none."""
    if config_entry.options.get(CONF_INDEX, True):
        return
    registry = er.async_get(hass)
    # Removal keeps what the user set on each entity in the registry's deleted
    # entities, so turning the option back on restores it.
    removed = [
        entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id)
        if entity.domain == Platform.SENSOR
        and entity.platform == DOMAIN
        and entity.unique_id.endswith(_INDEX_SUFFIX)
    ]
    for entity_id in removed:
        registry.async_remove(entity_id)

    summary = "Radoff config entry %s generates no index entities: %d removed"
    if not removed:
        # This runs at every setup with the option off, where having nothing
        # to remove is the normal case.
        _LOGGER.debug(summary, config_entry.entry_id, 0)
        return
    _LOGGER.info(summary, config_entry.entry_id, len(removed))


@callback
def _async_migrate_to_v3(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Bring a version 1 or 2 entry to version 3."""
    new_data = dict(config_entry.data)
    new_options = dict(config_entry.options)

    if config_entry.version == 1:
        new_options[CONF_INDEX] = new_data.pop(CONF_INDEX, True)
        new_data.pop(CONF_CLIENT_ID, None)
        new_data.pop(CONF_POOL_ID, None)
        new_data.pop(CONF_POOL_REGION, None)

    # Not translatable offline, and not kept either: it would leave a later
    # reader something that looks like a domain and is not one.
    legacy_domain_id = new_data.pop(_LEGACY_DOMAIN_ID_KEY, None)
    if legacy_domain_id:
        # The repair is the part a user can act on; which id was dropped is
        # for whoever is reading the entry alongside the registry.
        _LOGGER.info(
            "Config entry %s carried a domain id of an earlier Radoff API, "
            "which the current one cannot use: a repair will be raised to "
            "choose the domain again",
            config_entry.entry_id,
        )
        _LOGGER.debug(
            "The earlier domain id dropped from config entry %s is %s",
            config_entry.entry_id,
            legacy_domain_id,
        )
    elif not new_data.get(CONF_DOMAIN_PREFIX):
        # Info, not warning: this is the handover to the Repairs flow, not a
        # failure.
        _LOGGER.info(
            "Config entry %s has no %s: it predates multi-domain discovery. "
            "A repair will be raised to complete its configuration",
            config_entry.entry_id,
            CONF_DOMAIN_PREFIX,
        )

    _async_migrate_unique_ids_to_serial(hass, config_entry)

    hass.config_entries.async_update_entry(
        config_entry, data=new_data, options=new_options, version=3, minor_version=1
    )


# The key every pre-version-3 entry stored its domain under: a migration is
# the one place that still has to know a name nothing else uses.
_LEGACY_DOMAIN_ID_KEY = "domain_id"

# Legacy slug -> the measure that replaces it. Frozen literals, never derived
# from a live table: a migration records what it actually wrote.
_LEGACY_SLUG_TO_MEASURE = {
    "airqualityindex": "aqi_value",
    "airqualityindex_average": "aqi_value",
    "eco2": "eco2",
    "internal_temperature": "internal_temperature",
    "pm1": "pm1",
    "pm10": "pm10",
    "pm25": "pm25",
    "pressure": "pressure",
    "relative_humidity": "relative_humidity",
    "tvoc": "tvoc",
}

# Removed rather than kept when two slugs re-key onto one identifier: the
# loser of that collision could never receive a value again.
_REMOVABLE_ON_COLLISION = {"airqualityindex_average"}

# Measures whose unit changes with this migration: tvoc moves off µg/m³ onto
# the unit the API declares, which is not a concentration.
_UNIT_CHANGED_MEASURES = {"tvoc"}

# Suffix the qualitative sibling carries in its `unique_id`, distinct from its
# translation key `{measure}_index`.
_INDEX_SUFFIX = "-index"


def _parse_legacy_unique_id(unique_id: str) -> tuple[str, bool] | None:
    """Return `(slug, is_index)` for a legacy `unique_id`, or None."""
    if not unique_id.startswith(f"{DOMAIN}-"):
        return None

    remainder = unique_id.removeprefix(f"{DOMAIN}-")

    is_index = remainder.endswith(_INDEX_SUFFIX)
    if is_index:
        remainder = remainder.removesuffix(_INDEX_SUFFIX)

    _, separator, slug = remainder.rpartition("-")
    if not separator or not slug:
        return None

    return slug, is_index


@callback
def _async_serial_of_device(hass: HomeAssistant, device_id: str | None) -> str | None:
    """Return the Radoff serial number of one device registry entry."""
    if device_id is None:
        return None

    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None

    for domain, identifier in device.identifiers:
        if domain == DOMAIN:
            return identifier

    return None


@callback
def _async_clear_stale_unit_option(
    registry: er.EntityRegistry, entity_id: str, *, log_each_entity: bool
) -> None:
    """
    Drop a unit override the user set for a measure that no longer has that unit.

    Clears only the user's display-unit override, which Home Assistant would
    otherwise reject against a unit that no longer applies. It does not touch
    the long-term statistics: those live in the recorder, where a unit change
    closes one series and opens another, and a config-entry migration has no
    business rewriting a user's recorded history.
    """
    entry = registry.async_get(entity_id)
    if entry is None:
        return

    sensor_options = dict(entry.options.get("sensor") or {})
    if not sensor_options.pop("unit_of_measurement", None):
        return

    registry.async_update_entity_options(entity_id, "sensor", sensor_options or None)

    if not log_each_entity:
        return

    _LOGGER.info(
        "Cleared the display-unit override of %s: the measure it belonged to "
        "does not carry that unit any more",
        entity_id,
    )


@callback
def _async_migrate_unique_ids_to_serial(
    hass: HomeAssistant, config_entry: ConfigEntry, *, log_each_entity: bool = True
) -> None:
    """
    Re-key every entity of one entry onto `radoff-{serial}-{measure}`.

    Rewriting the `unique_id` rather than the entity is what keeps a user's
    history: the registry keeps the same `entity_id`, so states and
    statistics stay attached to it, and every dashboard and automation
    referring to it keeps working.

    A target identifier that is already taken is never overwritten -
    `unique_id` is unique registry-wide, and the duplicate would abort the
    migration - and an entity whose serial cannot be read from its device is
    left alone rather than guessed at. Entities carrying a bare slug are
    processed first, so where two of them map to one measure the pre-existing
    one, the one with the history, takes the identifier.

    With `log_each_entity` off only the summary is written. The setup runs
    this again at every reload and restart, and the entities left alone
    stay un-keyed and would be named in the log each time; the line per
    entity belongs to the one run that does the migration.
    """
    registry = er.async_get(hass)
    entity_entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)
    outcomes: Counter[str] = Counter()

    def migration_order(entity_entry: er.RegistryEntry) -> tuple[int, str]:
        parsed = _parse_legacy_unique_id(entity_entry.unique_id)
        deferred = parsed is not None and parsed[0] in _REMOVABLE_ON_COLLISION
        return (1 if deferred else 0, entity_entry.unique_id)

    for entity_entry in sorted(entity_entries, key=migration_order):
        parsed = _parse_legacy_unique_id(entity_entry.unique_id)
        if parsed is None:
            continue

        slug, is_index = parsed
        measure = _LEGACY_SLUG_TO_MEASURE.get(slug)
        if measure is None:
            continue

        serial = _async_serial_of_device(hass, entity_entry.device_id)
        if serial is None:
            outcomes["no_serial"] += 1
            if log_each_entity:
                _LOGGER.warning(
                    "Not migrating %s: it has no device to read a serial "
                    "number from, so its new unique_id cannot be computed",
                    entity_entry.entity_id,
                )
            continue

        new_unique_id = f"{DOMAIN}-{serial}-{measure}"
        if is_index:
            new_unique_id += _INDEX_SUFFIX

        if new_unique_id == entity_entry.unique_id:
            continue

        collision_entity_id = registry.async_get_entity_id(
            entity_entry.domain, entity_entry.platform, new_unique_id
        )
        if collision_entity_id is not None:
            outcome = _async_handle_collision(
                registry, entity_entry, slug, collision_entity_id
            )
            outcomes[outcome] += 1
            if log_each_entity:
                _async_log_collision(
                    outcome, entity_entry, new_unique_id, collision_entity_id
                )
            continue

        if measure in _UNIT_CHANGED_MEASURES:
            _async_clear_stale_unit_option(
                registry, entity_entry.entity_id, log_each_entity=log_each_entity
            )

        registry.async_update_entity(
            entity_entry.entity_id, new_unique_id=new_unique_id
        )

        outcomes["migrated"] += 1
        if not log_each_entity:
            continue

        # The entity_id is the handle a support request is written around and
        # is visible in the interface anyway; the pair of identifiers is what
        # a registry query needs, and carries the serial.
        _LOGGER.info(
            "Migrated %s onto its serial-based identifier",
            entity_entry.entity_id,
        )
        _LOGGER.debug(
            "Migrated %s from unique_id %s to %s",
            entity_entry.entity_id,
            entity_entry.unique_id,
            new_unique_id,
        )

    _async_log_migration_summary(config_entry, outcomes)


@callback
def _async_log_migration_summary(
    config_entry: ConfigEntry, outcomes: Counter[str]
) -> None:
    """Log what a whole migration run did, silent when it did nothing."""
    summary = (
        "Radoff entity migration of config entry %s: %d migrated, %d removed "
        "as duplicates, %d left alone (%d with no device to read a serial "
        "from, %d whose new identifier belongs to another entity)"
    )
    args = (
        config_entry.entry_id,
        outcomes["migrated"],
        outcomes["removed"],
        outcomes["no_serial"] + outcomes["kept"],
        outcomes["no_serial"],
        outcomes["kept"],
    )

    if not outcomes:
        # This runs again at every setup, where having nothing to do is the
        # normal case and one line per restart would be noise.
        _LOGGER.debug(summary, *args)
        return

    _LOGGER.info(summary, *args)


@callback
def _async_handle_collision(
    registry: er.EntityRegistry,
    entity_entry: er.RegistryEntry,
    slug: str,
    collision_entity_id: str,
) -> str:
    """
    Deal with one entity whose new identifier is already someone else's.

    The line between the two outcomes is whether the entity has anything
    left to lose: one that lost the race for a measure by construction can
    never receive a value again and is removed, the only removal this
    migration performs. Everything else is left alone - the colliding entity
    may belong to another config entry entirely, and a genuine ambiguity is
    to report, not to resolve by guessing.

    Returns
    -------
        Which of the two outcomes this entity got, to count in the summary
        and to log.

    """
    if (
        slug in _REMOVABLE_ON_COLLISION
        and registry.async_get(collision_entity_id) is not None
    ):
        registry.async_remove(entity_entry.entity_id)
        return "removed"

    return "kept"


@callback
def _async_log_collision(
    outcome: str,
    entity_entry: er.RegistryEntry,
    new_unique_id: str,
    collision_entity_id: str,
) -> None:
    """Log what `_async_handle_collision` did to one entity, naming both entities."""
    if outcome == "removed":
        _LOGGER.warning(
            "Removing %s: its measure now lives on %s, and an entity that can "
            "never receive a value again is worse kept than removed",
            entity_entry.entity_id,
            collision_entity_id,
        )
        _LOGGER.debug(
            "%s was removed in favour of %s, which holds unique_id %s",
            entity_entry.entity_id,
            collision_entity_id,
            new_unique_id,
        )
        return

    _LOGGER.warning(
        "Not migrating %s: its new identifier is already held by %s. The "
        "entity is left untouched",
        entity_entry.entity_id,
        collision_entity_id,
    )
    _LOGGER.debug(
        "%s keeps unique_id %s: %s already holds %s",
        entity_entry.entity_id,
        entity_entry.unique_id,
        collision_entity_id,
        new_unique_id,
    )


def _scrubbed(config_entry: ConfigEntry, err: BaseException) -> str:
    """Return an exception's text with this entry's own identifiers held back."""
    data = config_entry.data
    return scrub(
        str(err),
        data.get(CONF_DOMAIN_PREFIX),
        data.get(CONF_USERNAME),
        data.get(CONF_API_KEY),
    )


async def async_setup_entry(
    hass: HomeAssistant, config_entry: RadoffConfigEntry
) -> bool:
    """Set up Radoff from a config entry."""
    _LOGGER.debug("Radoff async_setup_entry")

    # Repeated from the migration: a restart between the version bump and the
    # registry rewrite would leave entities un-keyed with nothing to notice.
    # Only the counts are written: what it leaves alone stays un-keyed and
    # would be named again at every reload and restart.
    _async_migrate_unique_ids_to_serial(hass, config_entry, log_each_entity=False)
    _async_remove_index_entities(hass, config_entry)

    # Fail here, translated, rather than three frames deeper as a bare
    # `KeyError` Home Assistant can neither retry nor explain.
    if not config_entry.data.get(CONF_DOMAIN_PREFIX):
        async_create_missing_domain_prefix_issue(hass, config_entry)
        msg = f"Config entry {config_entry.entry_id} has no {CONF_DOMAIN_PREFIX}"
        raise ConfigEntryError(
            msg,
            translation_domain=DOMAIN,
            translation_key=ISSUE_MISSING_DOMAIN_PREFIX,
        )

    # Any domain issue is stale once the entry has a domain it can poll.
    # Deleting one that was never created is a no-op.
    async_delete_domain_issues(hass, config_entry)

    coordinator = RadoffCoordinator(hass, config_entry)

    await coordinator.async_config_entry_first_refresh()

    # The order is forced: the refresh makes the types known, the platform
    # below consumes the schema. A failure here is retried, not completed.
    try:
        await coordinator.async_load_schemas()
    except (AuthInvalidError, AuthExpiredError, AuthChallengeRequiredError) as err:
        # The window the first refresh cannot cover: credentials that stop
        # working between that call and this one.
        key = (
            "auth_challenge_required"
            if isinstance(err, AuthChallengeRequiredError)
            else "auth_invalid"
        )
        raise ConfigEntryAuthFailed(
            **translated(key, error=_scrubbed(config_entry, err))
        ) from err
    except APIRateLimitError as err:
        # Retried with Home Assistant's own backoff, and named separately so
        # a rate-limited stage is recognisable in the log.
        text = _scrubbed(config_entry, err)
        _LOGGER.debug(
            "Radoff rate limit reached while fetching the measurement "
            "schema at setup (the API asked for ~%.1fs of room); Home "
            "Assistant will retry this entry: %s",
            err.retry_after,
            text,
        )
        raise ConfigEntryNotReady(
            **translated("schema_rate_limited", error=text)
        ) from err
    except Exception as err:
        text = _scrubbed(config_entry, err)
        _LOGGER.debug(
            "Radoff could not fetch the measurement schema at setup: %s. "
            "Home Assistant will retry this entry",
            text,
        )
        raise ConfigEntryNotReady(
            **translated("schema_unavailable", error=text)
        ) from err

    _async_settle_authentication(hass, config_entry)

    coordinator.radon_stats = RadonStatsCoordinator(hass, config_entry, coordinator)

    config_entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    # After the platforms, so a first install already has its radon sensor in
    # the registry. A failed read leaves the stats unknown, not the entry.
    await coordinator.radon_stats.async_refresh()

    return True


@callback
def _async_settle_authentication(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """
    Tidy what an entry keeps to authenticate, once it has polled successfully.

    A converted entry keeps its password until its key has answered a poll,
    and loses it here. A password entry is offered the move to a key where
    the public layer exists. No update listener is registered, so
    rewriting `data` here does not reload the entry.
    """
    is_api_key = config_entry.data.get(CONF_AUTH_MODE) == AUTH_MODE_API_KEY
    if is_api_key and CONF_PASSWORD in config_entry.data:
        hass.config_entries.async_update_entry(
            config_entry,
            data={k: v for k, v in config_entry.data.items() if k != CONF_PASSWORD},
        )
        _LOGGER.info(
            "Config entry %s now authenticates with its API key only: its "
            "password is no longer stored",
            config_entry.entry_id,
        )

    async_sync_switch_to_api_key_issue(
        hass, config_entry, offer=not is_api_key and environment().public_api
    )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: RadoffConfigEntry,
    device_entry: DeviceEntry,
) -> bool:
    """
    Let the device page remove a device the last poll did not deliver.

    A device the poll still delivers would only come back, so it is refused.
    An entry that is not loaded has no poll to ask, and the removal is let
    through rather than blocked on a setup that may never succeed; the
    unsupported-devices repair is then brought up to date at the next setup.
    Otherwise the repair is recomputed here without this device, which Home
    Assistant only drops from the registry once this returns.
    """
    if config_entry.state is not ConfigEntryState.LOADED:
        return True

    data = config_entry.runtime_data.data
    serials = {
        identifier
        for domain, identifier in device_entry.identifiers
        if domain == DOMAIN
    }
    if serials & {device.serial_number for device in data.devices}:
        return False

    async_sync_unsupported_devices_issue(
        hass, config_entry, data.ignored_devices.keys() - serials
    )
    return True


async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """
    Revoke the API key of an entry being removed, if it has one.

    Best effort: the removal goes ahead either way. A key left behind still
    counts against the account's limit, which is what the warning says.
    """
    async_forget_api_key_not_ready(hass, config_entry)
    if config_entry.data.get(CONF_AUTH_MODE) != AUTH_MODE_API_KEY:
        return

    api = PublicAPI(config_entry.data[CONF_API_KEY])
    try:
        await hass.async_add_executor_job(api.revoke_api_key)
    except APIConnectionError as err:
        _LOGGER.warning(
            "Could not revoke the Radoff API key of the removed entry %s (%s). "
            "If the key is still active, it counts against the account's limit "
            "of installations: adding Radoff again to this Home Assistant with "
            "the same Radoff account replaces it; otherwise contact Radoff "
            "support.",
            config_entry.entry_id,
            err,
        )
        return

    _LOGGER.debug("Revoked the Radoff API key of entry %s", config_entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: RadoffConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)
