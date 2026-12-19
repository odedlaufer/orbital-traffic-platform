"""When an object has no position (api/positions.py, ADR-0016)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from sgp4.api import jday

from api.positions import (
    EARTH_RADIUS_KM,
    NoPositionError,
    down_times,
    perigee_radius_km,
    position,
)
from api.state import epochs as epoch_column
from globe.fixture import elements
from screening.engine import Catalog
from tests.test_screening import elements as parse
from tests.test_screening import record


def minutes_below_surface(satellite: object, epoch: datetime) -> np.ndarray:
    """Every minute of 14 days at which SGP4 fails or puts the object below the surface."""
    minutes = np.arange(0, 14 * 1440 + 1, 1.0)
    jd, fraction = jday(*epoch.timetuple()[:5], epoch.second + epoch.microsecond / 1e6)
    errors, r, _ = satellite.sgp4_array(np.full(len(minutes), jd), fraction + minutes / 1440)  # type: ignore[attr-defined]
    below: np.ndarray = (errors != 0) | (np.linalg.norm(r, axis=1) < EARTH_RADIUS_KM)
    return below


def test_down_within_an_hour_of_first_going_below_and_never_for_the_others() -> None:
    table = elements()
    satellites = Catalog.from_table(table).satellites()
    epochs = epoch_column(table)

    downs = down_times(satellites, epochs)

    late = []
    for satellite, epoch, down in zip(satellites, epochs, downs, strict=True):
        below = minutes_below_surface(satellite, epoch)
        if not below.any():
            assert down is None
            continue
        first = epoch + timedelta(minutes=int(np.argmax(below)))
        assert down is not None
        assert (down.minute, down.second, down.microsecond) == (0, 0, 0)
        late.append((down - first).total_seconds() / 60)
    assert len(late) == 54  # transfer orbits that dip a few minutes per revolution among them
    assert max(late) < 60


def test_perigee_radius_of_two_body_orbits() -> None:
    radius = 7000.0
    circular = np.sqrt(398_600.8 / radius)
    states = np.array([[radius, 0, 0], [radius, 0, 0]]), np.array([[0, circular, 0], [0, 12.0, 0]])

    assert perigee_radius_km(*states) == pytest.approx([radius, 0.0])  # the second escapes


def test_position_refused_from_coming_down_on() -> None:
    [satellite] = Catalog.from_table(parse(record(1))).satellites()
    epoch = datetime(2026, 12, 15, 6, tzinfo=UTC)
    down = epoch + timedelta(hours=5)

    position(satellite, epoch, down - timedelta(seconds=1), down)
    with pytest.raises(NoPositionError, match="came down by 2026-12-15 11:00 UTC"):
        position(satellite, epoch, down, down)


def test_position_refused_where_sgp4_fails() -> None:
    falling = record(2, MEAN_MOTION=16.3, BSTAR=0.3, ECCENTRICITY=0.001)
    [satellite] = Catalog.from_table(parse(falling)).satellites()
    epoch = datetime(2026, 12, 15, 6, tzinfo=UTC)

    with pytest.raises(NoPositionError, match=r"^SGP4: "):
        position(satellite, epoch, epoch + timedelta(days=1), None)


def test_no_down_times_for_no_objects() -> None:
    assert down_times([], []) == []
