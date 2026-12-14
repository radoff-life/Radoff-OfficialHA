"""
Base entity for the radoff integration.

Only identity is captured at creation time; everything data-bearing is read
fresh from the coordinator, so a device leaving a poll shows within a cycle.
"""

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import (
    EVENT_DEVICE_REGISTRY_UPDATED,
    DeviceInfo,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.models import ConnectionState, RadoffDevice, Reading
from .const import (
    CONFIGURATION_URL,
    DEFAULT_BUILDING_NAMES,
    DEFAULT_ROOM_NAMES,
    DOMAIN,
    MODEL_NAMES,
    RADON_FIELD,
)
from .coordinator import RadoffCoordinator, RadonStatsCoordinator
from .redact import short_serial

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable
    from datetime import datetime

    from homeassistant.core import Event
    from homeassistant.helpers.device_registry import EventDeviceRegistryUpdatedData
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import RadoffConfigEntry

_LOGGER = logging.getLogger(__name__)


def suggested_area(device: RadoffDevice, building_names: Collection[str]) -> str | None:
    """
    Return the area a device's room maps to, or None when it has no real room.

    A room the backend names by default, or leaves empty, is no area. The room
    name is prefixed with its building, joined by an en dash, when the entry
    spans more than one building, so two rooms of the same name in different
    buildings do not share an area. The default building counts as one of
    them but is never written as a prefix.
    """
    room = device.room_name
    if not room or room in DEFAULT_ROOM_NAMES:
        return None

    building = device.building_name
    if len(building_names) > 1 and building and building not in DEFAULT_BUILDING_NAMES:
        return f"{building} – {room}"  # noqa: RUF001
    return room


def device_info_for(
    device: RadoffDevice, building_names: Collection[str]
) -> DeviceInfo:
    """Return the registry card of a device: identity, model, firmware, link, area."""
    # A None here would erase the registered version; a missing key keeps it.
    # Passed as a keyword, because HA 2026.12 deprecates item assignment.
    firmware: dict[str, Any] = {}
    if device.firmware_version is not None:
        firmware["sw_version"] = device.firmware_version
    return DeviceInfo(
        identifiers={(DOMAIN, device.serial_number)},
        name=device.name,
        manufacturer="Radoff",
        model=MODEL_NAMES.get(device.device_type, device.device_type),
        model_id=device.device_type,
        serial_number=device.serial_number,
        configuration_url=CONFIGURATION_URL,
        suggested_area=suggested_area(device, building_names),
        **firmware,
    )


def radon_stats_for(
    coordinator: RadoffCoordinator, device: RadoffDevice
) -> RadonStatsCoordinator | None:
    """Return the radon statistics of `device`, or None if it measures no radon."""
    if RADON_FIELD not in (coordinator.schemas.get(device.device_type) or {}):
        return None
    return coordinator.radon_stats


@callback
def async_add_new_devices(
    coordinator: RadoffCoordinator,
    config_entry: RadoffConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build: Callable[[RadoffDevice], Iterable[Entity]],
) -> None:
    """
    Add the entities `build` makes for each ready device, now and on every poll.

    Each serial is built once per platform: a device that misses a poll and
    comes back keeps the entities it has, and one that leaves keeps them too.
    A device the user removes from the registry is built again when it returns.
    """
    seen: set[str] = set()

    @callback
    def _async_forget_removed(event: Event[EventDeviceRegistryUpdatedData]) -> None:
        if event.data["action"] != "remove":
            return
        device = event.data["device"]
        if device.get("config_entry_id") != config_entry.entry_id:
            return
        for domain, serial in device["identifiers"]:
            if domain == DOMAIN:
                seen.discard(serial)

    @callback
    def _async_add_unseen() -> None:
        new = [
            device
            for device in coordinator.ready_devices()
            if device.serial_number not in seen
        ]
        if not new:
            return
        seen.update(device.serial_number for device in new)
        async_add_entities([entity for device in new for entity in build(device)])

    _async_add_unseen()
    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_unseen))
    config_entry.async_on_unload(
        coordinator.hass.bus.async_listen(
            EVENT_DEVICE_REGISTRY_UPDATED, _async_forget_removed
        )
    )


class RadoffEntity(CoordinatorEntity[RadoffCoordinator]):
    """Base class for Radoff entities backed by a single (device, field) pair."""

    _attr_has_entity_name = True

    # True for an entity whose state still holds while its device is disconnected.
    _available_while_disconnected = False

    def __init__(
        self,
        coordinator: RadoffCoordinator,
        device: RadoffDevice,
        field: str,
    ) -> None:
        """Initialize the entity from the device object seen when it was created."""
        super().__init__(coordinator, context=field)
        self._serial_number = device.serial_number
        self._device_info = device_info_for(device, coordinator.building_names)
        self.field = field

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        # Metadata only: field name and device serial, never a reading's value.
        _LOGGER.debug(
            "Refreshing %s for device %s",
            self.field,
            short_serial(self._serial_number),
        )
        super()._handle_coordinator_update()

    @property
    def _device(self) -> RadoffDevice | None:
        """Look up this entity's device fresh from the coordinator's current data."""
        return self.coordinator.get_device_by_serial(self._serial_number)

    @property
    def _reading(self) -> Reading | None:
        """Return this entity's current Reading, or None if not in this poll."""
        device = self._device
        if device is None:
            return None
        return device.readings.get(self.field)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info."""
        return self._device_info

    @property
    def unique_id(self) -> str:
        """Return unique id: `radoff-{serial_number}-{field}`."""
        return f"{DOMAIN}-{self._serial_number}-{self.field}"

    @property
    def measured_at(self) -> datetime | None:
        """Return the timestamp the API attached to this entity's own reading."""
        reading = self._reading
        return None if reading is None else reading.measured_at

    @property
    def _device_reachable(self) -> bool:
        """
        Return whether this entity's device is reachable in the last poll.

        Reachability is `connection_state`, never the presence of a reading: a
        connected device can report no telemetry for hours, because the API
        searches a 6-hour window and does not widen it. Only an explicit
        `disconnected` takes entities down, and only those whose state no
        longer holds then; an unrecognised status leaves them available. A
        device missing from the poll is not reachable.
        """
        device = self._device
        if device is None:
            return False

        return (
            self._available_while_disconnected
            or device.connection_state is not ConnectionState.DISCONNECTED
        )

    @property
    def available(self) -> bool:
        """Return whether the last poll succeeded and the device is reachable."""
        return super().available and self._device_reachable

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """
        Expose the two timestamps and the two statuses a support case needs.

        The timestamps answer different questions: `last_measured_at` is when
        the device produced data, `connection_status_updated_at` when its
        connection last *changed* - not when it was last checked, so an old
        value beside `connected` is a stable device, not a frozen field. Keys
        whose value is unknown are omitted, so an attribute that is present is
        always a fact.
        """
        device = self._device
        if device is None:
            return None

        attributes: dict[str, Any] = {}
        measured_at = self.measured_at
        if measured_at is not None:
            attributes["last_measured_at"] = measured_at.isoformat()
        if device.connection_status is not None:
            attributes["connection_status"] = device.connection_status
        if device.connection_status_updated_at is not None:
            attributes["connection_status_updated_at"] = (
                device.connection_status_updated_at.isoformat()
            )
        if device.status is not None:
            attributes["status"] = device.status

        return attributes or None
