"""Reference level each radon-measuring device's annual average is held to."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, RADON_DEFAULT_REFERENCE_LEVEL, RADON_REFERENCE_LEVELS
from .entity import async_add_new_devices, device_info_for, radon_stats_for

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import RadoffConfigEntry
    from .api import RadoffDevice
    from .coordinator import RadoffCoordinator, RadonStatsCoordinator

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: RadoffConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one reference level per radon-measuring device, new devices included."""
    coordinator = config_entry.runtime_data

    def _build(device: RadoffDevice) -> Iterator[RadoffRadonReferenceLevel]:
        radon_stats = radon_stats_for(coordinator, device)
        if radon_stats is not None:
            yield RadoffRadonReferenceLevel(coordinator, device, radon_stats)

    async_add_new_devices(coordinator, config_entry, async_add_entities, _build)


class RadoffRadonReferenceLevel(SelectEntity, RestoreEntity):
    """The radon level, in Bq/m³, a device's annual average is compared with."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "radon_reference_level"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_current_option = str(RADON_DEFAULT_REFERENCE_LEVEL)

    def __init__(
        self,
        coordinator: RadoffCoordinator,
        device: RadoffDevice,
        radon_stats: RadonStatsCoordinator,
    ) -> None:
        """Initialize the level of `device`, held in `radon_stats`."""
        self._serial_number = device.serial_number
        self._radon_stats = radon_stats
        self._attr_options = [str(level) for level in RADON_REFERENCE_LEVELS]
        self._attr_unique_id = f"{DOMAIN}-{device.serial_number}-radon_reference_level"
        self._attr_device_info = device_info_for(device, coordinator.building_names)

    async def async_added_to_hass(self) -> None:
        """Restore the level saved before a restart and hand it to the statistics."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in self.options:
            self._attr_current_option = last.state
        self._radon_stats.set_reference_level(
            self._serial_number, int(self._attr_current_option)
        )

    async def async_select_option(self, option: str) -> None:
        """Hold the device to the level `option`."""
        self._attr_current_option = option
        self._radon_stats.set_reference_level(self._serial_number, int(option))
        self.async_write_ha_state()
