"""Binary sensors: each device's cloud connection, each Sense's radon verdict."""

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.models import ConnectionState
from .const import (
    DOMAIN,
    RADON_DEFAULT_REFERENCE_LEVEL,
    RADON_MIN_HOURS_FOR_VERDICT,
)
from .coordinator import RadoffCoordinator, RadonStatsCoordinator
from .entity import (
    RadoffEntity,
    async_add_new_devices,
    device_info_for,
    radon_stats_for,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import RadoffConfigEntry
    from .api import RadoffDevice

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: RadoffConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary sensors of every device, new devices included."""
    coordinator = config_entry.runtime_data

    def _build(
        device: RadoffDevice,
    ) -> Iterator[RadoffCloudConnectionSensor | RadoffRadonAboveReferenceSensor]:
        yield RadoffCloudConnectionSensor(coordinator, device, "cloud_connection")
        radon_stats = radon_stats_for(coordinator, device)
        if radon_stats is not None:
            yield RadoffRadonAboveReferenceSensor(coordinator, device, radon_stats)

    async_add_new_devices(coordinator, config_entry, async_add_entities, _build)


class RadoffCloudConnectionSensor(RadoffEntity, BinarySensorEntity):
    """Whether a device is connected to the Radoff cloud, per `connection_status`."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "cloud_connection"
    _available_while_disconnected = True

    @property
    def is_on(self) -> bool | None:
        """Return the connection, or `None` for a status outside the known two."""
        device = self._device
        if device is None:
            return None
        state = device.connection_state
        if state is ConnectionState.INDETERMINATE:
            return None
        return state is ConnectionState.CONNECTED


class RadoffRadonAboveReferenceSensor(
    CoordinatorEntity[RadonStatsCoordinator], BinarySensorEntity
):
    """Whether a device's annual radon average is above its reference level."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "radon_above_reference"

    def __init__(
        self,
        coordinator: RadoffCoordinator,
        device: RadoffDevice,
        radon_stats: RadonStatsCoordinator,
    ) -> None:
        """Initialize the verdict of `device`, read from `radon_stats`."""
        super().__init__(radon_stats)
        self._serial_number = device.serial_number
        self._attr_unique_id = f"{DOMAIN}-{device.serial_number}-radon_above_reference"
        self._attr_device_info = device_info_for(device, coordinator.building_names)

    @property
    def _reference_level(self) -> int:
        """Return the level this device is held to, the default until it has one."""
        return self.coordinator.reference_levels.get(
            self._serial_number, RADON_DEFAULT_REFERENCE_LEVEL
        )

    @property
    def is_on(self) -> bool | None:
        """Return the verdict, or `None` while the annual average has too few hours."""
        data = self.coordinator.data
        stats = None if data is None else data.get(self._serial_number)
        if (
            stats is None
            or stats.average_annual is None
            or stats.hours_annual < RADON_MIN_HOURS_FOR_VERDICT
        ):
            return None
        return stats.average_annual > self._reference_level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the reference level the verdict is given against."""
        return {"reference_level": self._reference_level}
