"""Class which represent the Radoff sensor entity."""

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfRadiationConcentration
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .entity import RadoffEntity, async_add_new_devices, radon_stats_for
from .redact import short_serial

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import RadoffConfigEntry
    from .api import RadoffDevice
    from .coordinator import RadoffCoordinator, RadonStatsCoordinator
    from .radon import RadonStats
    from .schema import MeasureSpec

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

# The radon statistics sensors of a Sense; each key is its `RadonStats` field
# behind a `radon_` prefix.
RADON_STAT_KEYS = (
    "radon_average_24h",
    "radon_average_7d",
    "radon_average_30d",
    "radon_average_annual",
    "radon_peak_24h",
)

# Long windows, left for the user to switch on.
RADON_STATS_DISABLED_BY_DEFAULT = frozenset({"radon_average_7d", "radon_average_30d"})


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: RadoffConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors of every device, new devices included."""
    _LOGGER.debug("Radoff async_setup_entry")

    coordinator: RadoffCoordinator = config_entry.runtime_data

    def _build(
        device: RadoffDevice,
    ) -> Iterator[RadoffSensor | RadoffLastDataSensor | RadoffRadonStatSensor]:
        yield from _device_sensors(coordinator, device)
        yield RadoffLastDataSensor(coordinator, device, "last_data_received")
        radon_stats = radon_stats_for(coordinator, device)
        if radon_stats is not None:
            for key in RADON_STAT_KEYS:
                yield RadoffRadonStatSensor(coordinator, device, key, radon_stats)

    async_add_new_devices(coordinator, config_entry, async_add_entities, _build)


def _device_sensors(
    coordinator: RadoffCoordinator, device: RadoffDevice
) -> Iterator[RadoffSensor]:
    """
    Yield every entity of one device, driven by its type's schema.

    The schema's order, not the payload's, so a declared measure absent from
    this poll still gets its entity - showing its last known value, or
    `unknown`. The schema is served per type, so a device with a measure
    switched off on the instance gets an entity that stays empty: from here
    that is indistinguishable from a field not sent yet.

    Then any telemetry field the schema does not declare, as a bare number
    with no unit, device class or bands.
    """
    specs = coordinator.schemas.get(device.device_type) or {}

    if not specs:
        # A supported type the catalogue does not know. The device and its
        # data are kept; the warning is logged at load time.
        _LOGGER.debug(
            "No measurement schema for device %s (type '%s'): building its "
            "entities from telemetry alone",
            short_serial(device.serial_number),
            device.device_type,
        )

    for spec in specs.values():
        yield RadoffSensor(coordinator=coordinator, device=device, spec=spec)

        if coordinator.data.generate_index and spec.ranges:
            yield RadoffSensor(
                coordinator=coordinator, device=device, spec=spec, is_index=True
            )

    for field in device.readings:
        if field in specs:
            continue
        _LOGGER.debug(
            "Telemetry field %s of device %s is not declared by the schema "
            "of type '%s': exposed as a raw value, without unit or bands",
            field,
            short_serial(device.serial_number),
            device.device_type,
        )
        yield RadoffSensor(
            coordinator=coordinator, device=device, spec=None, field=field
        )


class RadoffSensor(RadoffEntity, RestoreSensor):
    """
    A sensor representing a Radoff reading (raw value or qualitative index).

    Unit, device class, thresholds and qualitative states all come from the
    `MeasureSpec` the API served for this device's type. `spec` is `None` for
    a telemetry field the schema does not describe: a bare number, named
    after its own field.

    This class keeps the one piece of state `RadoffEntity` refuses to: the
    last value published and the timestamp it arrived with. An available
    entity has to show something, and silence is not absence, so it shows the
    last known value rather than `unknown` and history stays continuous. The
    cost is a value that can be arbitrarily old while the state looks
    current; `last_measured_at` always carries the timestamp of the value
    actually shown.

    A measure is named through `translation_key`, so one the backend adds
    after this release arrives unnamed until its translation does.
    """

    def __init__(
        self,
        coordinator: RadoffCoordinator,
        device: RadoffDevice,
        spec: MeasureSpec | None,
        field: str | None = None,
        *,
        is_index: bool = False,
    ) -> None:
        """Initialize the sensor."""
        name = spec.name if spec is not None else field
        if name is None:
            msg = "RadoffSensor needs either a MeasureSpec or a field name"
            raise ValueError(msg)

        super().__init__(coordinator, device, name)
        self._spec = spec
        self._is_index = is_index

        # The last value published, refreshed by every poll that carries a
        # reading and read by every poll that does not.
        self._last_native_value: int | float | str | None = None
        self._last_measured_at: datetime | None = None

        if spec is None:
            # A translation key with nothing behind it leaves the entity
            # nameless, so the spaced-out field name stands in.
            self._attr_translation_key = None
            self._attr_name = name.replace("_", " ").capitalize()
        else:
            self._attr_translation_key = f"{name}_index" if is_index else name

        if is_index:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(spec.statuses) if spec is not None else []
        elif spec is not None:
            self._attr_device_class = spec.device_class
            self._attr_suggested_display_precision = spec.suggested_display_precision
            self._attr_suggested_unit_of_measurement = spec.suggested_unit

    async def async_added_to_hass(self) -> None:
        """
        Register with the coordinator, then recover the last value.

        The order of the last two lines matters: restoring after remembering
        would reinstate a value from the previous run over one just received.
        """
        await super().async_added_to_hass()
        await self._restore_last_value()
        self._remember_current_value()

    async def _restore_last_value(self) -> None:
        """
        Seed the value cache from this entity's own state before the restart.

        The value comes back typed from `RestoreSensor`; the timestamp comes
        from the restored state's attributes, where it is published, so a
        restored value does not look measured at the moment of the restart.
        Everything a restore can be missing leaves the cache empty.
        """
        stored = await self.async_get_last_sensor_data()
        if (
            stored is not None
            and isinstance(stored.native_value, int | float | str)
            and not isinstance(stored.native_value, bool)
        ):
            self._last_native_value = stored.native_value

        last_state = await self.async_get_last_state()
        if last_state is None:
            return

        restored_measured_at = last_state.attributes.get("last_measured_at")
        if isinstance(restored_measured_at, str):
            self._last_measured_at = dt_util.parse_datetime(restored_measured_at)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Remember this poll's value, if it brought one, then write the state."""
        self._remember_current_value()
        super()._handle_coordinator_update()

    @callback
    def _remember_current_value(self) -> None:
        """
        Copy this poll's value into the cache, or leave the cache alone.

        Called before every state write rather than from `native_value`,
        which is read by the state machine, templates and diagnostics alike
        and must not mutate the entity. A poll with no reading is the case
        the cache exists for, not an erasure.
        """
        value = self._live_native_value()
        if value is None:
            return
        self._last_native_value = value
        self._last_measured_at = super().measured_at

    def _live_native_value(self) -> int | float | str | None:
        """
        Return the value this poll carries for this entity, or `None`.

        The reading-to-state conversion, with no memory in it: `None` means
        this poll has nothing for this entity, never "the value is unknown".
        No scaling is applied - values arrive in the unit they declare.
        """
        reading = self._reading
        if reading is None:
            return None

        raw_val = reading.value
        val = int(raw_val) if isinstance(raw_val, int) else float(raw_val)

        if self._is_index:
            return None if self._spec is None else self._spec.status_for(val)
        return val

    @property
    def native_value(self) -> int | float | str | None:
        """
        Return this poll's value, or the last one this entity published.

        The fallback keeps history continuous across a quiet device, so
        automations do not have to special-case `unknown` on every gap.
        `None` is left only when there is no last value at all. It does not
        make the value look fresh: `measured_at` reports the timestamp of the
        value being shown.
        """
        live = self._live_native_value()
        return live if live is not None else self._last_native_value

    @property
    def measured_at(self) -> datetime | None:
        """
        Return the timestamp of the value this entity is actually showing.

        A remembered value keeps the timestamp it arrived with, so the
        attribute ages while the state does not and an old radon figure is
        visible for what it is. The device's own telemetry timestamp is never
        borrowed: it would stamp a fresh time on a value that has not moved.
        """
        if self._reading is not None:
            return super().measured_at
        return self._last_measured_at

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit the API declared, in Home Assistant's own terms."""
        if self._is_index or self._spec is None:
            return None
        return None if self._spec.ha_unit is None else str(self._spec.ha_unit)

    @property
    def state_class(self) -> SensorStateClass | None:
        """Return the state class: every numeric reading is a measurement."""
        if self._is_index:
            return None
        return SensorStateClass.MEASUREMENT

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """
        Add the measure's own labels to the attributes the base class exposes.

        `measure_label` and `measure_acronym` are what the API calls this
        measure. They are attributes, not the entity name: the name stays
        translated in the user's language, while these say what the backend
        called it - which is what a support case needs when the two disagree.
        """
        attributes = super().extra_state_attributes or {}
        if self._spec is None:
            return attributes or None

        extra = {
            key: value
            for key, value in (
                ("measure_label", self._spec.label),
                ("measure_acronym", self._spec.acronym),
            )
            if value
        }
        merged = {**attributes, **extra}
        return merged or None

    @property
    def unique_id(self) -> str:
        """Return unique id."""
        base = super().unique_id
        return base if not self._is_index else f"{base}-index"


class RadoffLastDataSensor(RadoffEntity, RestoreSensor):
    """When the Radoff cloud last heard from a device, kept through silent polls."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_data_received"
    _available_while_disconnected = True

    _last_received: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Register, restore the last timestamp, then take this poll's."""
        await super().async_added_to_hass()
        stored = await self.async_get_last_sensor_data()
        if stored is not None and isinstance(stored.native_value, datetime):
            self._last_received = stored.native_value
        self._remember_current_value()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Remember this poll's timestamp, if it brought one, then write the state."""
        self._remember_current_value()
        super()._handle_coordinator_update()

    @callback
    def _remember_current_value(self) -> None:
        """Copy this poll's timestamp into the cache, or leave the cache alone."""
        live = self._live_timestamp()
        if live is not None:
            self._last_received = live

    def _live_timestamp(self) -> datetime | None:
        """Return the telemetry timestamp this poll carries, or `None`."""
        device = self._device
        return None if device is None else device.telemetry_timestamp

    @property
    def native_value(self) -> datetime | None:
        """Return this poll's timestamp, or the last one received."""
        live = self._live_timestamp()
        return live if live is not None else self._last_received


class RadoffRadonStatSensor(RadoffEntity, SensorEntity):
    """
    An average or the 24-hour peak of a Sense's radon, in Bq/m³.

    Available while its Sense is reachable and the statistics could be read,
    whether or not the last API poll succeeded: it keeps the last computation.
    It is written when either coordinator updates.
    """

    # No device class: a radon trigger on a device or area would pick these
    # alongside the reading.
    _attr_native_unit_of_measurement = (
        UnitOfRadiationConcentration.BECQUEREL_PER_CUBIC_METER
    )
    _attr_suggested_display_precision = 0
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: RadoffCoordinator,
        device: RadoffDevice,
        key: str,
        radon_stats: RadonStatsCoordinator,
    ) -> None:
        """Initialize the sensor of `key` for `device`, reading from `radon_stats`."""
        super().__init__(coordinator, device, key)
        self._radon_stats = radon_stats
        self._attr_translation_key = key
        self._attr_entity_registry_enabled_default = (
            key not in RADON_STATS_DISABLED_BY_DEFAULT
        )

    async def async_added_to_hass(self) -> None:
        """Register with both coordinators."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._radon_stats.async_add_listener(self._handle_coordinator_update)
        )

    @property
    def available(self) -> bool:
        """Return whether the Sense is reachable and its statistics were read."""
        return self._device_reachable and self._radon_stats.last_update_success

    def _stats(self) -> RadonStats | None:
        """Return this device's stats, or `None` while there are none."""
        data = self._radon_stats.data
        return None if data is None else data.get(self._serial_number)

    @property
    def native_value(self) -> float | None:
        """Return the value of this sensor's statistic, or `None` when unset."""
        stats = self._stats()
        if stats is None:
            return None
        value: float | None = getattr(stats, self.field.removeprefix("radon_"))
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return, on a known annual average, the days of data it rests on."""
        stats = self._stats()
        if (
            self.field != "radon_average_annual"
            or stats is None
            or stats.average_annual is None
        ):
            return None
        return {"days_with_data": round(stats.hours_annual / 24, 1)}
