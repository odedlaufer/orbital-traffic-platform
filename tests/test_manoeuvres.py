"""Manoeuvre detection (FR-AN2) on made-up orbits: what must be found, and what must not (DQ-13)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from analytics.manoeuvres import (
    DAY,
    LOWER,
    PLANE,
    RAISE,
    Orbits,
    analyse,
    check_false_alarms,
    detect,
    group_of,
)
from analytics.population import AnalyticsError
from tests.test_history import obj, satcat
from tests.test_storm_impact import mean_motion
from validate.checks import Severity
from validate.physics import EARTH_RADIUS_KM

DAYS = 200
START = datetime(2025, 1, 1, tzinfo=UTC).timestamp()


def orbits(
    altitude: float = 550,
    *,
    m_per_day: float = 40,
    noise_m: float = 3,
    burns: dict[float, float] | None = None,
    tilts: dict[float, float] | None = None,
    storm: tuple[int, float] | None = None,
) -> Orbits:
    """Two element sets a day; `burns` are {day: km}, `tilts` {day: degrees}."""
    random = np.random.default_rng(7)
    days = np.arange(0, DAYS, 0.5) + random.uniform(0, 0.2, DAYS * 2)
    sinking = np.full(DAYS + 1, m_per_day / 1000)
    if storm:
        sinking[storm[0] : storm[0] + 2] *= storm[1]
    lost = np.interp(days, np.arange(DAYS + 2), np.concatenate([[0], np.cumsum(sinking)]))
    sma = EARTH_RADIUS_KM + altitude - lost + random.normal(0, noise_m / 1000, len(days))
    inclination = 53 + 0.0001 * days + random.normal(0, 0.0003, len(days))
    for day, km in (burns or {}).items():
        sma = sma + km * (days > day)
    for day, degrees in (tilts or {}).items():
        inclination = inclination + degrees * (days > day)
    return Orbits(START + days * DAY, sma, sma - EARTH_RADIUS_KM - 5, inclination)


def found(subject: Orbits) -> list[tuple[int, str]]:
    return [(round((m.start - START) / DAY), m.kind) for m in detect(subject).manoeuvres]


def test_raise_and_lower_with_their_size() -> None:
    result = detect(orbits(burns={50: 1.5, 100: -0.3, 101: -0.2, 150: 0.1}))

    assert [m.kind for m in result.manoeuvres] == [RAISE, LOWER, RAISE]
    sizes = [m.delta_a_km for m in result.manoeuvres]
    assert sizes == pytest.approx([1.5, -0.5, 0.1], abs=0.02), "two steps in a row are one"
    assert result.steps == DAYS * 2 - 1
    assert result.flagged == 4


def test_plane_change() -> None:
    assert found(orbits(tilts={80: 0.03})) == [(80, PLANE)]
    assert found(orbits(tilts={80: 0.01})) == []


def test_weeks_of_raising_are_one_manoeuvre() -> None:
    [raising] = detect(orbits(350, burns={60 + n / 2: 1.0 for n in range(60)})).manoeuvres

    assert raising.kind == RAISE
    assert (raising.end - raising.start) / DAY == pytest.approx(30, abs=2)
    assert raising.delta_a_km == pytest.approx(60, abs=2)


def test_sinking_alone_is_not_a_manoeuvre() -> None:
    assert found(orbits(m_per_day=60)) == []
    assert found(orbits(m_per_day=60, storm=(100, 2.2))) == [], "a storm doubles the drag"
    assert found(orbits(m_per_day=60, noise_m=40)) == [], "the noise of the object counts"


def test_light_debris_may_sink_fast() -> None:
    assert found(orbits(720, m_per_day=150, storm=(100, 2.0))) == [], "ten times the typical"


def test_satellite_that_stops_holding_its_height_is_not_lowering() -> None:
    sinking = np.interp(np.arange(DAYS * 2) / 2, [100, 102], [0, 0.24])  # 120 m a day at 550 km
    subject = orbits(m_per_day=0)
    subject.sma_km[:] -= sinking

    assert found(subject) == []


def test_controlled_descent_is_lowering() -> None:
    descent = np.interp(np.arange(DAYS * 2) / 2, [100, 130], [0, 90])
    subject = orbits(m_per_day=0)
    subject.sma_km[:] -= descent

    [(day, kind), *_] = found(subject)
    assert (day, kind) == (100, LOWER)


def test_single_bad_orbit_is_not_a_manoeuvre() -> None:
    subject = orbits()
    subject.sma_km[200] += 2.0
    subject.inclination[300] += 0.1

    assert found(subject) == []


def test_what_cannot_be_judged_is_left_out() -> None:
    burn = orbits(burns={100: 1.5})
    keep = np.r_[0:196, 206:400]  # no element sets for five days around the burn
    gap = Orbits(*(column[keep] for column in vars(burn).values()))

    assert detect(gap).steps == len(keep) - 2
    assert found(gap) == []
    assert found(orbits(290, m_per_day=0, burns={100: 1.5})) == [], "close to re-entry"
    assert found(orbits(20_000, m_per_day=0, burns={100: 1.5})) == [], "not in low Earth orbit"
    few = Orbits(*(column[:20] for column in vars(burn).values()))
    assert detect(few).steps == 0


@pytest.mark.parametrize(
    ("norad_id", "overrides", "group"),
    [
        (25544, {}, "space station"),
        (1, {"object_name": "STARLINK-1", "ops_status_code": "-"}, "Starlink"),
        (1, {}, "other active"),
        (1, {"ops_status_code": "-"}, "inactive satellite"),
        (1, {"object_type": "DEB"}, "debris"),
        (1, {"object_type": "R/B"}, "rocket body"),
        (1, {"object_type": "UNK"}, "unknown"),
    ],
)
def test_kind_of_object(norad_id: int, overrides: dict[str, Any], group: str) -> None:
    assert group_of(obj(norad_id, **overrides)) == group


def elements(**subjects: Orbits) -> pa.Table:
    return pa.concat_tables(
        pa.table(
            {
                "norad_id": pa.array([int(name[1:])] * len(o.seconds), pa.int64()),
                "epoch": pa.array((o.seconds * 1e6).astype(np.int64), pa.int64()).cast(
                    pa.timestamp("us", "UTC")
                ),
                "mean_motion": mean_motion(o.sma_km),
                "eccentricity": np.full(len(o.seconds), 0.001),
                "inclination": o.inclination,
            }
        )
        for name, o in subjects.items()
    )


def test_tables_and_false_alarms() -> None:
    metadata = satcat(
        obj(25544, "ISS (ZARYA)"),
        obj(2, "DEB", object_type="DEB"),
        obj(3, "DEB", object_type="DEB"),
    )
    table = elements(n25544=orbits(420, burns={50: 1.5, 100: 2.0}), n2=orbits(), n3=orbits(700))

    tables = analyse(table, metadata)

    rows = tables["manoeuvres"].to_pylist()
    assert [(r["norad_id"], r["type"], round(r["delta_a_km"], 1)) for r in rows] == [
        (25544, RAISE, 1.5),
        (25544, RAISE, 2.0),
    ]
    quality = {row["object_group"]: row for row in tables["manoeuvre_quality"].to_pylist()}
    assert (quality["debris"]["objects"], quality["debris"]["steps_flagged"]) == (2, 0)
    assert quality["debris"]["median_step_m"] is None
    assert quality["space station"]["raises"] == 2
    assert quality["space station"]["per_object_year"] == pytest.approx(2 / (DAYS / 365.25), 0.02)
    assert check_false_alarms(tables["manoeuvre_quality"]).passed

    # The same orbits as debris: every manoeuvre found is a false alarm.
    burning = {50.0 + n * 5: 1.0 for n in range(5)}
    wrong = analyse(elements(n2=orbits(burns=burning)), metadata)
    check = check_false_alarms(wrong["manoeuvre_quality"])
    assert (check.passed, check.severity) == (False, Severity.WARN)
    assert "5 of 399 steps" in check.detail


def test_nothing_to_search_is_an_error() -> None:
    with pytest.raises(AnalyticsError):
        analyse(elements(n2=orbits()), satcat(obj(3)))
