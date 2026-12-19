"""Positions on request (FR-API2): SGP4 for the orbit, Skyfield for latitude and longitude.

SGP4 takes UTC. Skyfield turns its TEME frame into latitude, longitude and height above the WGS84
ellipsoid; that agrees to 0 m with an independent conversion (ADR-0015).

A position is refused once the object has come down: from the first whole UTC hour after the epoch
at which SGP4 fails or the orbit it gives passes below the surface (`down_times`, once per commit
for the whole catalog). Checking the orbit and not the position catches orbits that dip below the
surface for a few minutes per revolution. After coming down SGP4 goes on with positions that mean
nothing, and two implementations of it differ there by hundreds of km (ADR-0016). A position above
escape speed or below the surface at that moment is refused too (ADR-0009).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
import numpy.typing as npt
from sgp4.api import SGP4_ERRORS, Satrec, SatrecArray, jday
from skyfield.api import EarthSatellite, load, wgs84

from screening.engine import in_orbit

MAX_FROM_EPOCH = timedelta(days=14)
EARTH_RADIUS_KM = 6378.135  # WGS-72, as SGP4: below it python-sgp4 reports error 6
EARTH_MU = 398_600.8  # km3/s2, WGS-72
HOUR_S = 3600
HOURS_AT_ONCE = 48  # 32,715 objects x 48 hours of positions: 38 MB
UNIX_JD = 2_440_587.5  # Julian date of 1970-01-01 00:00 UTC
Floats = npt.NDArray[np.float64]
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


def position(satellite: Satrec, epoch: datetime, when: datetime, down: datetime | None) -> Position:
    """Where the object of `satellite` (elements of `epoch`) is at `when` (all aware).

    `down`: when the object came down, from `down_times`.
    """
    when = when.astimezone(UTC)  # SGP4 reads the clock fields
    if abs(when - epoch) > MAX_FROM_EPOCH:
        days = MAX_FROM_EPOCH.days
        raise NoPositionError(f"{when:%Y-%m-%d %H:%M} UTC is more than {days} days from the epoch")
    if down is not None and when >= down:
        raise NoPositionError(f"the object came down by {down:%Y-%m-%d %H:%M} UTC")
    jd, fraction = _julian(when)
    error, r, v = satellite.sgp4(jd, fraction)
    if error:
        raise NoPositionError(f"SGP4: {SGP4_ERRORS.get(error, error)}")
    if np.linalg.norm(r) < EARTH_RADIUS_KM:
        raise NoPositionError("SGP4 puts the object below the surface")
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


def perigee_radius_km(position_km: Floats, velocity_kms: Floats) -> Floats:
    """Lowest point of the two-body orbit through each state; 0 for an orbit that is not closed."""
    distance = np.linalg.norm(position_km, axis=-1)
    energy = np.einsum("...i,...i->...", velocity_kms, velocity_kms) / 2 - EARTH_MU / distance
    momentum = np.linalg.norm(np.cross(position_km, velocity_kms), axis=-1)
    with np.errstate(divide="ignore", invalid="ignore"):
        axis = -EARTH_MU / (2 * energy)
        eccentricity = np.sqrt(np.maximum(0.0, 1 + 2 * energy * momentum**2 / EARTH_MU**2))
        radius: Floats = np.where(energy < 0, axis * (1 - eccentricity), 0.0)
    return radius


def down_times(satellites: list[Satrec], epochs: list[datetime]) -> list[datetime | None]:
    """Per object the first whole UTC hour from its epoch to 14 days after it at which SGP4 fails
    or its orbit passes below the surface; None if there is none."""
    if not satellites:
        return []
    epoch_s = np.array([e.timestamp() for e in epochs])
    first_hour = int(np.ceil(epoch_s.min() / HOUR_S))
    last_hour = int(np.floor((epoch_s.max() + MAX_FROM_EPOCH.total_seconds()) / HOUR_S))
    found = np.full(len(satellites), np.inf)
    array = SatrecArray(satellites)
    for start in range(first_hour, last_hour + 1, HOURS_AT_ONCE):
        hours = np.arange(start, min(start + HOURS_AT_ONCE, last_hour + 1))
        seconds = hours.astype(np.float64) * HOUR_S
        days = seconds / 86_400.0 + UNIX_JD
        jd = np.floor(days)
        errors, r, v = array.sgp4(jd, days - jd)
        down = (errors != 0) | (perigee_radius_km(r, v) < EARTH_RADIUS_KM)
        inside = (seconds >= epoch_s[:, None]) & (
            seconds <= epoch_s[:, None] + MAX_FROM_EPOCH.total_seconds()
        )
        down &= inside
        first = np.where(down.any(axis=1), seconds[np.argmax(down, axis=1)], np.inf)
        found = np.minimum(found, first)
    return [None if np.isinf(s) else datetime.fromtimestamp(s, UTC) for s in found]


def _julian(when: datetime) -> tuple[float, float]:
    jd, fraction = jday(when.year, when.month, when.day, when.hour, when.minute, when.second)
    return jd, fraction + when.microsecond / 86_400e6


def speed(velocity_kms: tuple[float, float, float]) -> float:
    return float(np.linalg.norm(velocity_kms))
