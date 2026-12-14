"""
The per-device-type measurement schema, as the API itself serves it.

Units, labels and thresholds are read at setup from `measures-ranges`, one
call per type, and never hardcoded: there is no table to fall back on.
"""

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDensity,
    UnitOfPressure,
    UnitOfRadiationConcentration,
    UnitOfRatio,
    UnitOfTemperature,
)

_LOGGER = logging.getLogger(__name__)

# API unit -> Home Assistant unit, whose own set is a closed enumeration. The
# AQI is dimensionless; `V - Ix` passes through as a literal string.
HA_UNITS: dict[str, str | None] = {
    "Pa": UnitOfPressure.PA,
    "%": PERCENTAGE,
    "ppm": UnitOfRatio.PARTS_PER_MILLION,
    "µg/m³": UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
    "°C": UnitOfTemperature.CELSIUS,
    "Bq/m³": UnitOfRadiationConcentration.BECQUEREL_PER_CUBIC_METER,
    "V - Ix": "V - Ix",
    "": None,
}

# Measure -> device class, where one fits. Three stay without one: tvoc is in
# `V - Ix`, not a concentration; aqi_value is on a 1-5 scale, while the AQI
# class means EPA 0-500; Home Assistant has no class for ch4.
DEVICE_CLASSES: dict[str, SensorDeviceClass] = {
    "internal_temperature": SensorDeviceClass.TEMPERATURE,
    "relative_humidity": SensorDeviceClass.HUMIDITY,
    "pressure": SensorDeviceClass.PRESSURE,
    "eco2": SensorDeviceClass.CO2,
    "pm1": SensorDeviceClass.PM1,
    "pm25": SensorDeviceClass.PM25,
    "pm10": SensorDeviceClass.PM10,
    "co": SensorDeviceClass.CO,
    "radon_bqm3": SensorDeviceClass.RADON,
}

# Measure -> display precision Home Assistant is asked to show it with, in
# decimal places. A measure not listed gets none, and Home Assistant shows
# what it infers or the raw value.
SUGGESTED_PRECISION: dict[str, int] = {
    "radon_bqm3": 0,
    "eco2": 0,
    "tvoc": 0,
    "pm1": 1,
    "pm25": 1,
    "pm10": 1,
    "internal_temperature": 1,
    "relative_humidity": 0,
    "pressure": 0,
    "aqi_value": 1,
    "co": 1,
    "ch4": 0,
}

# Measure -> unit Home Assistant is asked to show it in at registration. Radon
# has two units, and a US-customary install would otherwise pick pCi/L for a
# new entity; the user can still change it on the entity.
SUGGESTED_UNITS: dict[str, str] = {
    "radon_bqm3": UnitOfRadiationConcentration.BECQUEREL_PER_CUBIC_METER,
}

# Sorting key for a measure whose `pos` is missing or not an integer: after
# every measure that has one, then alphabetically (see `build_specs`).
_POS_LAST = (1, 0)
_POS_PRESENT = 0


@dataclass(frozen=True)
class Band:
    """One qualitative band: a status and the value it reaches up to."""

    status: str
    upper_bound: float | None = None


@dataclass(frozen=True)
class MeasureSpec:
    """
    Everything the API declares about one measure of one device type.

    `unit` is what the API sent, `ha_unit` that string resolved against
    `HA_UNITS`. `ranges` holds the bands in the order served, which is the
    order the backend intends: `high` sits between `excellent` and `good`.
    """

    name: str
    label: str | None = None
    unit: str | None = None
    ha_unit: str | None = None
    data_type: str | None = None
    ranges: tuple[Band, ...] = ()
    pos: int | None = None
    acronym: str | None = None

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Return the Home Assistant device class of this measure, if one fits."""
        return DEVICE_CLASSES.get(self.name)

    @property
    def suggested_display_precision(self) -> int | None:
        """Return the decimal places this measure is shown with, if one is set."""
        return SUGGESTED_PRECISION.get(self.name)

    @property
    def suggested_unit(self) -> str | None:
        """Return the unit this measure is shown in at registration, if one is set."""
        return SUGGESTED_UNITS.get(self.name)

    @property
    def statuses(self) -> tuple[str, ...]:
        """Return the band statuses in the order the API served them."""
        return tuple(band.status for band in self.ranges)

    def status_for(self, value: float) -> str | None:
        """Return the qualitative status `value` falls in, or `None` if unbanded."""
        if not self.ranges:
            return None
        for band in self.ranges:
            if band.upper_bound is not None and value <= band.upper_bound:
                return band.status
        return self.ranges[-1].status


def resolve_ha_unit(unit: str | None, *, measure: str, device_type: str) -> str | None:
    """Map an API unit onto a Home Assistant one, warning about anything unknown."""
    if unit is None:
        return None
    if unit in HA_UNITS:
        return HA_UNITS[unit]

    _LOGGER.warning(
        "Radoff measure '%s' (device type '%s') declares unit '%s', which "
        "this integration cannot map onto a Home Assistant unit: the entity "
        "is created without one. If the unit is real, it belongs in "
        "`schema.py::HA_UNITS`",
        measure,
        device_type,
        unit,
    )
    return None


def _build_bands(raw_ranges: Any) -> tuple[Band, ...]:
    """Build the band tuple of one measure, preserving the order served."""
    if not isinstance(raw_ranges, list):
        return ()

    bands: list[Band] = []
    for raw_band in raw_ranges:
        if not isinstance(raw_band, dict):
            continue
        status = raw_band.get("status")
        if not isinstance(status, str) or not status:
            continue
        upper_bound = raw_band.get("upperBound")
        bands.append(
            Band(
                status=status,
                upper_bound=(
                    float(upper_bound)
                    if isinstance(upper_bound, int | float)
                    and not isinstance(upper_bound, bool)
                    else None
                ),
            )
        )
    return tuple(bands)


def _sort_key(spec: MeasureSpec) -> tuple[tuple[int, int], str]:
    """Order measures by `pos`, then by name; one without `pos` goes last."""
    if isinstance(spec.pos, int):
        return ((_POS_PRESENT, spec.pos), spec.name)
    return (_POS_LAST, spec.name)


def build_specs(payload: Any, *, device_type: str) -> dict[str, MeasureSpec]:
    """Turn a `measures-ranges` response into `{measure name: MeasureSpec}`."""
    if not isinstance(payload, dict):
        _LOGGER.warning(
            "Radoff measures-ranges for device type '%s' is not an object "
            "(%s): no schema for this type",
            device_type,
            type(payload).__name__,
        )
        return {}

    specs: list[MeasureSpec] = []
    for name, raw_measure in payload.items():
        if not isinstance(name, str) or not isinstance(raw_measure, dict):
            continue

        unit = raw_measure.get("unit")
        pos = raw_measure.get("pos")
        specs.append(
            MeasureSpec(
                name=name,
                label=raw_measure.get("label"),
                unit=unit if isinstance(unit, str) else None,
                ha_unit=resolve_ha_unit(
                    unit if isinstance(unit, str) else None,
                    measure=name,
                    device_type=device_type,
                ),
                data_type=raw_measure.get("dataType"),
                ranges=_build_bands(raw_measure.get("ranges")),
                pos=pos if isinstance(pos, int) and not isinstance(pos, bool) else None,
                acronym=raw_measure.get("acronym"),
            )
        )

    return {spec.name: spec for spec in sorted(specs, key=_sort_key)}
