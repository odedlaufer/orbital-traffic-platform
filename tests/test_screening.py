"""Conjunction screening (ADR-0009): known encounters, brute force, and SGP4 reference values."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pytest
import ray
from scipy.optimize import least_squares
from sgp4.api import jday
from skyfield.api import EarthSatellite, load

from analytics.population import Inputs
from ingest.omm import parse_omm
from screening import parallel as parallel_module
from screening.engine import (
    CONJUNCTION_SCHEMA,
    Catalog,
    Counts,
    Screener,
    Settings,
    deduplicate,
)
from screening.pairs import label_pairs
from screening.parallel import RangeResult, Screening, screen, screen_range, split
from screening.publish import check_conjunctions, conjunction_stats
from screening.run import print_screening, select_objects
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


def test_decayed_object_with_an_absurd_speed_does_not_widen_the_search() -> None:
    """SGP4 gives this one 23 million km/s around step 18, and no error."""
    gone = record(400, MEAN_MOTION=15.9, BSTAR=0.039, INCLINATION=97.7)
    gone |= {"EPOCH": "2026-12-11T06:00:00.000000"}
    shell = crowded_shell(300)
    steps = range(80)

    expected, usual = screener(*shell, hours=1).screen(steps)
    table, counts = screener(*shell, gone, hours=1).screen(steps)

    assert counts.lost_objects == 1
    assert counts.pairs < 1.1 * usual.pairs
    assert table.equals(expected)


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

    result = screen(table, settings, workers=1)
    result = replace(result, conjunctions=label_pairs(result.conjunctions, inputs.satcat))
    print_screening(result, settings, inputs)

    output = capsys.readouterr().out
    assert "4 objects, 241 steps of 30 s" in output
    assert "flying together" in output
    assert "7 VISITOR / 100001 ?" in output


def passes(*rows: tuple[int, int, float, float, float]) -> pa.Table:
    """Conjunctions from (primary, secondary, hours from the start, miss, relative speed)."""
    return pa.Table.from_pylist(
        [
            {
                "primary_id": one,
                "secondary_id": other,
                "tca": START + timedelta(hours=hours),
                "miss_km": miss,
                "rel_speed_kms": speed,
                "primary_age_h": 1.0,
                "secondary_age_h": 1.0,
            }
            for one, other, hours, miss, speed in rows
        ],
        schema=CONJUNCTION_SCHEMA,
    )


def test_ray_gives_the_same_result_as_one_core() -> None:
    table = elements(*crowded_shell(150))
    settings = Settings(START, hours=5, report_km=15.0)

    alone = screen(table, settings, workers=1)
    parallel = screen(table, settings, workers=2)

    assert parallel.conjunctions.equals(alone.conjunctions)
    assert parallel.counts == alone.counts
    assert alone.conjunctions.num_rows > 30
    assert (alone.workers, parallel.workers) == (1, 2)


@pytest.mark.chaos("CH-4")
def test_a_dead_worker_is_run_again_with_the_same_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    table = elements(*crowded_shell(150))
    settings = Settings(START, hours=48, report_km=15.0)
    alone = screen(table, settings, workers=1)
    died = tmp_path / "died"

    def dies_once(catalog: Catalog, settings: Settings, steps: range) -> RangeResult:
        if not died.exists():
            died.touch()
            os._exit(1)  # the worker process ends, as if killed
        return screen_range(catalog, settings, steps)

    monkeypatch.setattr(parallel_module, "screen_range", dies_once)
    parallel = screen(table, settings, workers=2)

    assert died.exists()
    assert parallel.conjunctions.equals(alone.conjunctions)
    assert parallel.counts == alone.counts


@pytest.mark.skipif(
    sys.platform != "linux", reason="Ray's memory monitor runs on Linux only, as in Docker"
)
def test_the_run_fails_when_ray_kills_workers_for_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAY_memory_usage_threshold", "0.01")  # every worker is over the limit
    monkeypatch.delenv("RAY_task_oom_retries", raising=False)
    table = elements(*crowded_shell(150))
    started = time.perf_counter()

    with pytest.raises(ray.exceptions.OutOfMemoryError):
        screen(table, Settings(START, hours=5, report_km=15.0), workers=2)

    assert time.perf_counter() - started < 60  # Ray's default: repeated without end


def test_steps_are_split_without_gaps_or_overlap() -> None:
    ranges = split(8_641, 240)

    assert [step for r in ranges for step in r] == list(range(8_641))
    assert len(ranges) == 37


class TestChecks:
    ids = pa.chunked_array([[1, 2, 3]])
    good = (1, 2, 10.0, 0.5, 10.0)

    def failed(self, *rows: tuple[int, int, float, float, float]) -> dict[str, str]:
        results = check_conjunctions(passes(*rows), Settings(START), self.ids)
        return {r.check: r.detail for r in results if not r.passed}

    def test_plausible_results_pass(self) -> None:
        assert self.failed(self.good, (1, 2, 20.0, 5.0, 10.0), (2, 3, 72.0, 1.0, 0.01)) == {}
        assert self.failed() == {}

    @pytest.mark.parametrize(
        ("row", "problem"),
        [
            ((1, 2, 11.0, 5.1, 10.0), "1 too far apart"),
            ((1, 2, 72.1, 1.0, 10.0), "1 outside the horizon"),
            ((1, 2, -0.1, 1.0, 10.0), "1 outside the horizon"),
            ((1, 9, 10.0, 1.0, 10.0), "1 with an object that was not screened"),
        ],
    )
    def test_implausible_approach_blocks(
        self, row: tuple[int, int, float, float, float], problem: str
    ) -> None:
        assert self.failed(self.good, row) == {"DQ-10": f"2 approaches; {problem}"}

    def test_pair_listed_twice_blocks(self) -> None:
        assert "1 listed twice" in self.failed(self.good, self.good)["DQ-11"]
        assert "1 pairs in the wrong order" in self.failed((2, 1, 1.0, 1.0, 10.0))["DQ-11"]


def labelled(conjunctions: pa.Table) -> pa.Table:
    metadata = satcat(
        obj(1, "STARLINK-1"),
        obj(2, "STARLINK-2"),
        obj(3, "STARLINK-3", ops_status_code="-"),
        obj(4, "ONEWEB-1"),
        obj(5, "ONEWEB-2"),
        obj(6, "LEMUR-2-A"),
        obj(7, "LEMUR-2-B"),
        obj(8, "FENGYUN 1C DEB", object_type="DEB", ops_status_code=None),
        obj(9, "SL-8 R/B", object_type="R/B", ops_status_code="+"),
        obj(10, None),
    )
    return label_pairs(conjunctions, metadata)


@pytest.mark.parametrize(
    ("one", "other", "kind", "constellation"),
    [
        (1, 2, "within Starlink", "Starlink"),
        (4, 5, "within OneWeb", "OneWeb"),
        (1, 4, "Starlink / other active", None),
        (1, 3, "Starlink / uncontrolled", None),  # 3 no longer works: a real risk
        (6, 7, "other active / other active", None),  # no fixed places in the constellation
        (4, 8, "other active / uncontrolled", None),
        (8, 9, "uncontrolled / uncontrolled", None),
        (1, 10, "Starlink / other active", None),
        (8, 99, "uncontrolled / uncontrolled", None),  # 99 is not in SATCAT yet
    ],
)
def test_kind_of_pair(one: int, other: int, kind: str, constellation: str | None) -> None:
    [row] = labelled(passes((one, other, 1.0, 0.5, 7.0))).to_pylist()

    assert (row["pair_kind"], row["constellation"]) == (kind, constellation)


def test_labels_leave_the_approaches_as_they_were() -> None:
    before = passes((1, 2, 1.0, 0.5, 7.0), (1, 8, 2.0, 4.0, 7.0), (1, 8, 3.0, 4.0, 7.0))

    after = labelled(before)

    assert after.select(before.schema.names).equals(before)
    assert labelled(passes()).num_rows == 0


def test_breakdown_by_look_ahead_and_kind_of_pair() -> None:
    conjunctions = labelled(
        passes(
            (1, 2, 1.0, 0.5, 7.0),
            (1, 2, 11.9, 3.0, 7.0),
            (1, 2, 12.1, 3.0, 7.0),
            (1, 4, 1.0, 3.0, 7.0),
            (4, 8, 71.0, 0.9, 7.0),
            (1, 2, 2.0, 0.1, 0.01),  # flying together
        )
    )

    rows = conjunction_stats(conjunctions, Settings(START), "r").to_pylist()

    assert {
        (r["from_hour"], r["pair_kind"]): (r["passes"], r["passes_within_1km"]) for r in rows
    } == {
        (0, "within Starlink"): (2, 1),
        (12, "within Starlink"): (1, 0),
        (0, "Starlink / other active"): (1, 0),
        (60, "other active / uncontrolled"): (1, 1),
    }


def test_passes_within_a_constellation_are_not_listed(capsys: pytest.CaptureFixture[str]) -> None:
    found = labelled(passes((1, 2, 1.0, 0.05, 7.0), (1, 3, 2.0, 0.06, 7.0), (4, 8, 2.0, 5.0, 7.0)))
    result = Screening(found, Counts(), objects=10, workers=1, seconds=1.0)
    names = satcat(obj(1, "STARLINK-1"), obj(2, "STARLINK-2"), obj(3, "STARLINK-3"))
    inputs = Inputs("c", "20261215T080000Z", "x", elements(record(1)), names)

    print_screening(result, Settings(START), inputs)

    output = capsys.readouterr().out
    assert "1 of the passes are within one constellation" in output
    assert "  2 passing within 5 km\n  1 passing within 1 km\n  1 passing within 0.1 km" in output
    assert "1 STARLINK-1 / 3 STARLINK-3" in output
    assert "1 STARLINK-1 / 2 STARLINK-2" not in output
