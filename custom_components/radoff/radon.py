"""Radon averages and 24-hour peak, computed from hourly statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from collections.abc import Sequence

    from homeassistant.components.recorder.statistics import StatisticsRow

WINDOW_24H = timedelta(hours=24)
WINDOW_7D = timedelta(days=7)
WINDOW_30D = timedelta(days=30)
WINDOW_ANNUAL = timedelta(days=365)


class HourlyRadon(NamedTuple):
    """One hour of radon statistics: its start, mean and maximum."""

    start: datetime
    mean: float | None
    max: float | None


@dataclass(frozen=True)
class RadonStats:
    """Radon averages per window, the 24-hour peak and the annual sample size."""

    average_24h: float | None
    average_7d: float | None
    average_30d: float | None
    average_annual: float | None
    peak_24h: float | None
    hours_annual: int


def _average(rows: Sequence[HourlyRadon], since: datetime) -> tuple[float | None, int]:
    """Return the mean of the hourly means from `since` on, and how many there are."""
    means = [r.mean for r in rows if r.start >= since and r.mean is not None]
    if not means:
        return None, 0
    return sum(means) / len(means), len(means)


def compute_radon_stats(rows: Sequence[HourlyRadon], now: datetime) -> RadonStats:
    """Compute the averages and the 24-hour peak of `rows` as of `now`."""
    since_24h = now - WINDOW_24H
    maxima = [r.max for r in rows if r.start >= since_24h and r.max is not None]
    annual, hours_annual = _average(rows, now - WINDOW_ANNUAL)
    return RadonStats(
        average_24h=_average(rows, since_24h)[0],
        average_7d=_average(rows, now - WINDOW_7D)[0],
        average_30d=_average(rows, now - WINDOW_30D)[0],
        average_annual=annual,
        peak_24h=max(maxima) if maxima else None,
        hours_annual=hours_annual,
    )


def hourly_rows(rows: Sequence[StatisticsRow]) -> list[HourlyRadon]:
    """Turn the recorder's hourly rows, timestamped in seconds, into `HourlyRadon`."""
    return [
        HourlyRadon(
            start=dt_util.utc_from_timestamp(row["start"]),
            mean=row.get("mean"),
            max=row.get("max"),
        )
        for row in rows
    ]
