"""
The Repairs issues of this integration, every id scoped per entry.

Two lead to the domain re-selection flow, one to the move onto an API key;
the others only report: registered devices of a type no longer supported,
and an API key that has not become usable.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    API_KEY_NOT_READY_GRACE_SECONDS,
    DOMAIN,
    ISSUE_API_KEY_NOT_READY,
    ISSUE_DOMAIN_ACCESS_DENIED,
    ISSUE_MISSING_DOMAIN_PREFIX,
    ISSUE_SWITCH_TO_API_KEY,
    ISSUE_UNSUPPORTED_DEVICES,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def _issue_id(issue: str, config_entry: ConfigEntry) -> str:
    """Return the per-entry id of one of this module's issues."""
    return f"{issue}_{config_entry.entry_id}"


def _placeholders(config_entry: ConfigEntry) -> dict[str, str]:
    """Return the placeholders every repair of an entry is rendered with."""
    return {"username": config_entry.data.get(CONF_USERNAME, config_entry.title)}


@callback
def async_create_missing_domain_prefix_issue(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Raise the fixable repair for an entry with no usable domain."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(ISSUE_MISSING_DOMAIN_PREFIX, config_entry),
        data={"entry_id": config_entry.entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_MISSING_DOMAIN_PREFIX,
        translation_placeholders=_placeholders(config_entry),
    )


@callback
def async_create_domain_access_denied_issue(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Raise the fixable repair for an entry the API answers 403 on."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(ISSUE_DOMAIN_ACCESS_DENIED, config_entry),
        data={"entry_id": config_entry.entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_DOMAIN_ACCESS_DENIED,
        translation_placeholders=_placeholders(config_entry),
    )


@callback
def async_delete_domain_issues(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Clear both domain repairs for an entry that no longer needs them."""
    for issue in (ISSUE_MISSING_DOMAIN_PREFIX, ISSUE_DOMAIN_ACCESS_DENIED):
        ir.async_delete_issue(hass, DOMAIN, _issue_id(issue, config_entry))


@callback
def async_sync_unsupported_devices_issue(
    hass: HomeAssistant, config_entry: ConfigEntry, ignored_serials: Collection[str]
) -> None:
    """
    Raise or clear the repair for registered devices of an unsupported type.

    Only devices already in this entry's registry count: one that was never
    registered has nothing to lose and nothing to explain. The repair is not
    fixable - removing a device is the user's call, made from its page - and
    it is tied to the entry, so it goes when the entry does.
    """
    names = sorted(
        device.name_by_user or device.name or serial
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), config_entry.entry_id
        )
        for domain, serial in device.identifiers
        if domain == DOMAIN and serial in ignored_serials
    )
    issue_id = _issue_id(ISSUE_UNSUPPORTED_DEVICES, config_entry)

    if not names:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=config_entry.entry_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNSUPPORTED_DEVICES,
        translation_placeholders={
            **_placeholders(config_entry),
            "devices": ", ".join(names),
        },
    )


@callback
def async_sync_switch_to_api_key_issue(
    hass: HomeAssistant, config_entry: ConfigEntry, *, offer: bool
) -> None:
    """Raise or clear the repair offering a password entry the move to an API key."""
    issue_id = _issue_id(ISSUE_SWITCH_TO_API_KEY, config_entry)
    if not offer:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=config_entry.entry_id,
        data={"entry_id": config_entry.entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_SWITCH_TO_API_KEY,
        translation_placeholders=_placeholders(config_entry),
    )


# Where the first refusal of a not-yet-active key is kept, per entry. Outside
# the coordinator, which is rebuilt on every setup retry.
_NOT_READY_SINCE = "api_key_not_ready_since"


@callback
def async_note_api_key_not_ready(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Count one refusal of a not-yet-active key, raising the repair past the grace."""
    since = hass.data.setdefault(DOMAIN, {}).setdefault(_NOT_READY_SINCE, {})
    first = since.setdefault(config_entry.entry_id, dt_util.utcnow())
    if (dt_util.utcnow() - first).total_seconds() < API_KEY_NOT_READY_GRACE_SECONDS:
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(ISSUE_API_KEY_NOT_READY, config_entry),
        config_entry_id=config_entry.entry_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_API_KEY_NOT_READY,
        translation_placeholders=_placeholders(config_entry),
    )


@callback
def async_forget_api_key_not_ready(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Start the not-yet-active count over, and clear its repair."""
    since = hass.data.get(DOMAIN, {}).get(_NOT_READY_SINCE, {})
    if since.pop(config_entry.entry_id, None) is not None:
        ir.async_delete_issue(
            hass, DOMAIN, _issue_id(ISSUE_API_KEY_NOT_READY, config_entry)
        )
