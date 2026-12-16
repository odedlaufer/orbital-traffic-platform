"""Storms as intervals (FR-SW5), and how much faster objects sink during them (FR-AN3, FR-AN4).

The analysis is tested on made-up objects whose decay is known, with a storm effect built in.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pyarrow as pa
import pytest

from analytics.decay import (
    ALL_STORMS,
    CALM,
    DAY,
    Medians,
    analyse,
    build_tracks,
    calm_days,
    factor,
    midnights,
)
from analytics.population import AnalyticsError
from analytics.storms import PERIOD, KpValue, find_storms
from validate.physics import EARTH_RADIUS_KM, MU_KM3_S2, SECONDS_PER_DAY

START = datetime(2025, 1, 1, tzinfo=UTC)
DAYS = 300
EFFECT = {5.0: 1.2, 6.0: 1.5, 8.0: 2.2}  # how much faster objects sink for 3 days


def kp_values(*storms: tuple[int, float], days: int = DAYS) -> list[KpValue]:
    """Calm days with storms of 12 hours; a storm is (day it starts, Kp)."""
    values = [2.0] * (days * 8)
    for day, kp in storms:
        values[day * 8 : day * 8 + 4] = [kp] * 4
    return [KpValue(START + number * PERIOD, kp) for number, kp in enumerate(values)]


STORMS = [(day, [5.0, 6.0, 8.0][number % 3]) for number, day in enumerate(range(20, 280, 12))]


def mean_motion(sma_km: np.ndarray) -> np.ndarray:
    return np.sqrt(MU_KM3_S2 / sma_km**3) * SECONDS_PER_DAY / (2 * np.pi)


def sinking(
    norad_id: int, altitude: float, m_per_day: float, storms: list[tuple[int, float]]
) -> pa.Table:
    """Element sets every 8 hours with 2 m of noise."""
    random = np.random.default_rng(norad_id)
    hours = np.arange(0, DAYS * 24, 8.0)
    speed = np.ones(DAYS)
    for day, kp in storms:
        speed[day : day + 3] = EFFECT[kp]
    lost = np.interp(hours / 24, np.arange(DAYS + 1), np.concatenate([[0], np.cumsum(speed)]))
    sma = EARTH_RADIUS_KM + altitude - lost * m_per_day / 1000
    sma += random.normal(0, 0.002, len(sma))
    sma[100] += 3.0  # one confused element set
    epochs = [START + timedelta(hours=hour) for hour in hours]
    return pa.table(
        {
            "norad_id": pa.array([norad_id] * len(sma), pa.int64()),
            "epoch": pa.array(epochs, pa.timestamp("us", "UTC")),
            "mean_motion": mean_motion(sma),
            "eccentricity": np.full(len(sma), 0.001),
        }
    )


def test_storms_are_runs_with_short_breaks() -> None:
    hours = {0: 4.333, 3: 4.667, 6: 6.0, 9: 3.0, 30: 5.0, 33: 4.0, 60: 8.667}
    values = [KpValue(START + timedelta(hours=h), kp) for h, kp in hours.items()]

    storms = find_storms(values)

    assert [((s.start - START) / PERIOD, (s.end - START) / PERIOD) for s in storms] == [
        (1, 11),  # the break from 9 to 30 hours is shorter than a day
        (20, 21),
    ]
    assert [(s.max_kp, s.level) for s in storms] == [(6.0, "G2"), (8.667, "G4")]
    assert find_storms(values[:1]) == []


def test_calm_days_keep_away_from_activity_and_storms() -> None:
    strongest = np.array([2, 2, 4, 2, 2, 5, 2, 2, 2, 2, 2, np.nan, 2, 2], dtype=float)

    assert np.flatnonzero(calm_days(strongest)).tolist() == [1, 4, 9, 10, 13]


def test_track_drops_confused_element_sets_and_leaves_gaps_open() -> None:
    table = sinking(1, 500, 50, [])
    table = pa.concat_tables([table.slice(0, 300), table.slice(330)])  # ten days are missing
    [track] = build_tracks(table)

    assert len(track.seconds) == table.num_rows - 1
    heights = track.height(midnights(START, START + timedelta(days=DAYS))) - EARTH_RADIUS_KM
    assert heights[50] == pytest.approx(500 - 50 * 0.050, abs=0.01)
    assert np.isnan(heights[[0, 101, 105, 109]]).all()
    assert np.isfinite(heights[[1, 99, 111]]).all()
    assert build_tracks(table.slice(0, 5)) == []


def test_built_in_effect_is_found_per_level() -> None:
    objects = [sinking(n, 460 + n, 40 + n, STORMS) for n in range(1, 13)]
    objects += [sinking(n, 550, 400, []) for n in range(50, 60)]  # steer: not compared

    tables, passive = analyse(pa.concat_tables(objects), set(range(1, 13)), kp_values(*STORMS))

    rows = tables["storm_impact"].to_pylist()
    impact = {row["storm_level"]: row for row in rows}
    assert passive == 12
    assert [row["band_km"] for row in rows] == [400] * 5
    assert impact["G1"]["factor"] == pytest.approx(1.2, abs=0.05)
    assert impact["G2"]["factor"] == pytest.approx(1.5, abs=0.05)
    assert impact["G3 or more"]["factor"] == pytest.approx(2.2, abs=0.05)
    assert impact[CALM]["factor"] == pytest.approx(1.0, abs=0.02)
    assert impact["G2"]["factor_low"] < 1.5 < impact["G2"]["factor_high"] + 0.05
    assert impact[ALL_STORMS]["storms"] == tables["storms"].num_rows == len(STORMS)

    response = {
        row["day"]: row["factor"]
        for row in tables["storm_response"].to_pylist()
        if row["storm_level"] == "G3 or more"
    }
    assert [round(response[day], 1) for day in range(-2, 5)] == [1.0, 1.0, 2.2, 2.2, 2.2, 1.0, 1.0]

    tracks = tables["decay_tracks"]
    assert len(set(tracks.column("norad_id").to_pylist())) == 22
    by_day = {
        (row["norad_id"], (row["day"] - START.date()).days): row for row in tracks.to_pylist()
    }
    assert by_day[1, 26]["change_km"] == pytest.approx(-0.041, abs=0.01)
    assert by_day[1, 20]["kp_daily_max"] == 5.0


def test_band_where_nothing_sinks_is_left_out() -> None:
    objects = [sinking(n, 900, 0.1, STORMS) for n in range(1, 8)]

    tables, _ = analyse(pa.concat_tables(objects), set(range(1, 8)), kp_values(*STORMS))

    assert tables["storm_impact"].num_rows == tables["storm_response"].num_rows == 0
    assert tables["decay_tracks"].num_rows > 0


def test_nothing_to_compare_is_an_error() -> None:
    table = sinking(1, 500, 50, [])

    with pytest.raises(AnalyticsError, match="0 passive objects"):
        analyse(table, set(), kp_values(*STORMS))
    with pytest.raises(AnalyticsError, match="0 storms"):
        analyse(table, {1}, kp_values())


def test_interval_is_wide_if_storms_disagree() -> None:
    same = factor([Medians(-10, -20, 9)] * 10)
    mixed = factor([Medians(-10, -10, 9), Medians(-10, -30, 9)] * 5)

    assert same == (2.0, 2.0, 2.0)
    assert mixed[0] == 2.0
    assert mixed[1] < 1.6
    assert mixed[2] > 2.4


def test_midnights() -> None:
    days = midnights(START + timedelta(hours=1), START + timedelta(days=3))

    assert ((days - START.timestamp()) / DAY).tolist() == [1, 2]
