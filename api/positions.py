"""Positions on request (FR-API2): SGP4 for the orbit, Skyfield for latitude and longitude.

SGP4 takes UTC. Skyfield turns its TEME frame into latitude, longitude and height above the WGS84
ellipsoid; that agrees to 0 m with an independent conversion (ADR-0015).

A position above escape speed is refused, as in the screening (ADR-0009): SGP4 returns such speeds
for objects that have come down, without an error.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from sgp4.api import SGP4_ERRORS, Satrec, jday
from skyfield.api import EarthSatellite, load, wgs84

from screening.engine import in_orbit

MAX_FROM_EPOCH = timedelta(days=14)
TIMESCALE = load.timescale(builtin=True)  # leap seconds and UT1 shipped with Skyfield: no download


class NoPositionError(ValueError):
    """No meaningful position at that time."""


@dataclass(frozen=True)
class Position:
    position_km: tuple[float, float, float]  # TEME
    velocity_kms: tuple[float, float, float]
    latitude_deg: float
    longitude_deg: float
    height_km: float


def position(satellite: Satrec, epoch: datetime, when: datetime) -> Position:
    """Where the object of `satellite` (elements of `epoch`) is at `when` (both aware)."""
    when = when.astimezone(UTC)  # SGP4 reads the clock fields
    if abs(when - epoch) > MAX_FROM_EPOCH:
        days = MAX_FROM_EPOCH.days
        raise NoPositionError(f"{when:%Y-%m-%d %H:%M} UTC is more than {days} days from the epoch")
    second = when.second + when.microsecond / 1e6
    jd, fraction = jday(when.year, when.month, when.day, when.hour, when.minute, second)
    error, r, v = satellite.sgp4(jd, fraction)
    if error:
        raise NoPositionError(f"SGP4: {SGP4_ERRORS.get(error, error)}")
    if not in_orbit(np.asarray(r), np.asarray(v)):  # SGP4 can give a decayed object any speed
        raise NoPositionError("SGP4 gives a speed above escape speed: the object has come down")
    geocentric = EarthSatellite.from_satrec(satellite, TIMESCALE).at(TIMESCALE.from_datetime(when))
    latitude, longitude = wgs84.latlon_of(geocentric)
    return Position(
        position_km=(float(r[0]), float(r[1]), float(r[2])),
        velocity_kms=(float(v[0]), float(v[1]), float(v[2])),
        latitude_deg=float(latitude.degrees),
        longitude_deg=float(longitude.degrees),
        height_km=float(wgs84.height_of(geocentric).km),
    )


def speed(velocity_kms: tuple[float, float, float]) -> float:
    return float(np.linalg.norm(velocity_kms))
