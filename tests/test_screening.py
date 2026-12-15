"""Conjunction screening (ADR-0009): known encounters, brute force, and SGP4 reference values."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pytest
from scipy.optimize import least_squares
from sgp4.api import jday
from skyfield.api import EarthSatellite, load

from analytics.population import Inputs
from ingest.omm import parse_omm
from screening.engine import Catalog, Counts, Screener, Settings, deduplicate
from screening.run import Screening, print_screening, screen, select_objects
from tests.factories import omm_record
from tests.test_history import obj, satcat
from validate.physics import validate_physics

START = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
EPOCH = "2026-12-15T06:00:00.000000"


def record(norad_id: int, **orbit: Any) -> dict[str, Any]:
    circular = {"MEAN_MOTION": 15.2, "ECCENTRICITY": 0.0001, "BSTAR": 0.00001}
    return omm_record(NORAD_CAT_ID=norad_id, EPOCH=EPOCH, **(circular | orbit))


def elements(*records: dict[str, Any]) -> pa.Table:
    parsed = parse_omm(list(records), source="spacetrack", snapshot_ts=START)
    assert not parsed.rejected
    return validate_physics(parsed.table, START).valid


def screener(*records: dict[str, Any], **settings: Any) -> Screener:
    return Screener(Catalog.from_table(elements(*records)), Settings(START, **settings))


def state(single: dict[str, Any], seconds: float) -> tuple[npt.NDArray[Any], npt.NDArray[Any]]:
    one = screener(single)
    error, position, velocity = one.satellites[0].sgp4(
        one.start_jd, one.start_fraction + seconds / 86_400.0
    )
    assert error == 0
    return np.array(position), np.array(velocity)


def encounter(at_s: float, miss_km: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two records in different planes whose closest approach is `miss_km` at `at_s`."""
    target = record(100_001, INCLINATION=53.0, RA_OF_ASC_NODE=40.0, MEAN_ANOMALY=10.0)
    position, velocity = state(target, at_s)

    def visitor(x: npt.NDArray[Any]) -> dict[str, Any]:
        return record(
            7,
            INCLINATION=97.5,
            MEAN_MOTION=float(x[0]),
            RA_OF_ASC_NODE=float(x[1]) % 360,
            MEAN_ANOMALY=float(x[2]) % 360,
        )

    def error(x: npt.NDArray[Any]) -> npt.NDArray[Any]:
        other_position, other_velocity = state(visitor(x), at_s)
        across = np.cross(velocity, other_velocity)
        offset: npt.NDArray[Any] = (
            other_position - position - miss_km * across / np.linalg.norm(across)
        )
        return offset

    guesses = [(15.2, raan, anomaly) for raan in range(0, 360, 45) for anomaly in (20, 140, 260)]
    bounds = ([14.8, -400.0, -400.0], [15.6, 800.0, 800.0])
    for guess in guesses:
        solution = least_squares(error, guess, bounds=bounds, x_scale=(0.01, 1.0, 1.0), xtol=1e-15)
        if np.linalg.norm(solution.fun) < 1e-5:
            return target, visitor(solution.x)
    raise AssertionError("no encounter found")


@pytest.mark.parametrize("at_s", [4_000.0, 4_014.9, 4_015.0, 4_030.0])
def test_constructed_encounter_is_found_at_the_right_time(at_s: float) -> None:
    table, counts = screener(*encounter(at_s, miss_km=1.0), hours=2).screen(range(241))

    rows = [r for r in table.to_pylist() if r["miss_km"] < 1.5]
    assert len(rows) == 1
    [row] = rows
    assert abs(row["tca"] - (START + timedelta(seconds=at_s))) < timedelta(milliseconds=10)
    assert row["miss_km"] == pytest.approx(1.0, abs=1e-3)
    assert row["rel_speed_kms"] > 1.0
    assert (row["primary_id"], row["secondary_id"]) == (7, 100_001)
    assert row["primary_age_h"] == pytest.approx(2 + at_s / 3600, abs=1e-6)
    assert counts.steps == 241


def crowded_shell(count: int) -> list[dict[str, Any]]:
    rng = np.random.default_rng(7)
    return [
        record(
            i + 1,
            MEAN_MOTION=float(rng.normal(15.2, 0.002)),
            ECCENTRICITY=float(rng.uniform(0.0001, 0.002)),
            INCLINATION=float(rng.choice([43.0, 53.0, 74.0, 97.5])),
            RA_OF_ASC_NODE=float(rng.uniform(0, 360)),
            ARG_OF_PERICENTER=float(rng.uniform(0, 360)),
            MEAN_ANOMALY=float(rng.uniform(0, 360)),
        )
        for i in range(count)
    ]


def test_nothing_is_missed_compared_with_brute_force() -> None:
    """Every pair, every 2 seconds, without a tree or a filter."""
    s = screener(*crowded_shell(120), hours=2, report_km=15.0)
    found = {
        (r["primary_id"], r["secondary_id"], round((r["tca"] - START).total_seconds()))
        for r in s.screen(range(s.settings.steps))[0].to_pylist()
    }

    times = np.arange(-2, 7_203, 2.0)
    errors, positions, _ = s.array.sgp4(
        np.full(len(times), s.start_jd), s.start_fraction + times / 86_400.0
    )
    assert not errors.any()
    expected = set()
    for one in range(len(positions)):
        gaps = np.linalg.norm(positions[one + 1 :] - positions[one], axis=2)
        lowest = (gaps[:, 1:-1] < gaps[:, :-2]) & (gaps[:, 1:-1] <= gaps[:, 2:])
        for other, index in zip(*np.nonzero(lowest & (gaps[:, 1:-1] < 14.0)), strict=True):
            expected.add((one + 1, one + 2 + int(other), float(times[index + 1])))

    assert len(expected) > 10
    missed = [
        e for e in expected if not any(f[:2] == e[:2] and abs(f[2] - e[2]) <= 3 for f in found)
    ]
    assert missed == []


def test_ranges_can_be_screened_separately() -> None:
    s = screener(*crowded_shell(120), hours=2, report_km=15.0)
    whole, total = s.screen(range(s.settings.steps))

    parts = [s.screen(range(k, min(k + 50, s.settings.steps))) for k in range(0, 241, 50)]

    assert deduplicate(table for table, _ in parts).equals(whole)
    assert sum((c for _, c in parts), Counts()) == total
    assert whole.num_rows > 10


def test_satellites_flying_together_have_one_approach_per_close_point() -> None:
    """Same orbit, slightly different eccentricity: they swing around each other twice a lap."""
    pair = (
        record(1, ECCENTRICITY=0.0010, MEAN_ANOMALY=0.0, ARG_OF_PERICENTER=0.0),
        record(2, ECCENTRICITY=0.0012, MEAN_ANOMALY=0.0, ARG_OF_PERICENTER=0.0),
    )
    table, _ = screener(*pair, hours=24).screen(range(2_881))

    assert 29 <= table.num_rows <= 32, "two per orbit, 15.2 orbits a day"
    assert table.column("rel_speed_kms").to_numpy().max() < 0.1
    gaps = np.diff(table.column("tca").cast(pa.int64()).to_numpy()) / 1e6
    assert gaps.min() > 2_000, "one approach must not be reported twice"


def test_object_that_decays_during_the_window_does_not_stop_the_run() -> None:
    falling = record(3, MEAN_MOTION=16.45, BSTAR=0.05)
    table, counts = screener(*encounter(4_000.0, 1.0), falling, hours=48).screen(range(5_761))

    assert counts.lost_objects == 1
    assert table.num_rows >= 1


@pytest.mark.parametrize("count", [0, 1])
def test_nothing_to_compare(count: int) -> None:
    table, counts = screener(*crowded_shell(1)[:count], hours=0.1).screen(range(13))

    assert table.num_rows == 0
    assert counts.pairs == 0


def test_positions_agree_with_skyfield() -> None:
    """Skyfield reads the same OMM fields by its own path; units and epochs must agree."""
    records = [
        record(25_544, MEAN_MOTION=15.50103472, INCLINATION=51.64, BSTAR=0.0001),
        record(100_123, MEAN_MOTION=13.1, ECCENTRICITY=0.01, INCLINATION=98.7),
        record(5, MEAN_MOTION=2.3, ECCENTRICITY=0.72, INCLINATION=7.0),
    ]
    timescale = load.timescale(builtin=True)
    for single in records:
        reference = EarthSatellite.from_omm(timescale, {k: str(v) for k, v in single.items()})
        for hours in (0, 24, 72):
            when = START + timedelta(hours=hours)
            whole, fraction = jday(when.year, when.month, when.day, when.hour, 0, 0)
            error, expected, _ = reference.model.sgp4(whole, fraction)
            position, _ = state(single, hours * 3600.0)
            assert error == 0
            assert np.linalg.norm(position - np.array(expected)) < 0.001, "more than a metre"


def test_only_current_objects_in_leo_are_selected() -> None:
    table = elements(
        record(1),
        record(2, MEAN_MOTION=1.0027),  # geostationary
        record(3, MEAN_MOTION=2.3, ECCENTRICITY=0.72),  # transfer orbit: perigee in LEO
        record(4),  # decayed according to SATCAT
    )
    metadata = satcat(obj(1), obj(4, decay_date=date(2026, 12, 14)))
    inputs = Inputs("c", "20261215T080000Z", "20261215T080000Z", table, metadata)

    assert select_objects(inputs).column("norad_id").to_pylist() == [1, 3]


def test_summary_separates_passes_from_formations(capsys: pytest.CaptureFixture[str]) -> None:
    table = elements(
        *encounter(4_000.0, 1.0),
        record(20, RA_OF_ASC_NODE=200.0, ECCENTRICITY=0.0010, ARG_OF_PERICENTER=0.0),
        record(21, RA_OF_ASC_NODE=200.0, ECCENTRICITY=0.0012, ARG_OF_PERICENTER=0.0),
    )
    inputs = Inputs("c", "20261215T080000Z", "x", table, satcat(obj(7, "VISITOR")))
    settings = Settings(inputs.taken_at, hours=2)

    result: Screening = screen(table, settings)
    print_screening(result, settings, inputs)

    output = capsys.readouterr().out
    assert "4 objects, 241 steps of 30 s" in output
    assert "flying together" in output
    assert "7 VISITOR / 100001 ?" in output
