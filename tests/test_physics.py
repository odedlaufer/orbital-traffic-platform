"""Physics validators (DQ-03 to DQ-07) on known good and bad element sets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from ingest.omm import load_omm_json, parse_omm
from tests.factories import omm_record
from validate.physics import (
    REJECTED_SCHEMA,
    VALIDATED_SCHEMA,
    semi_major_axis_km,
    validate_physics,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
FRESH = (NOW - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S")


def table(*records: dict[str, Any]) -> pa.Table:
    result = parse_omm(list(records), source="celestrak", snapshot_ts=NOW)
    assert result.rejected == []
    return result.table


def record(**overrides: Any) -> dict[str, Any]:
    return omm_record(EPOCH=FRESH, **overrides)


def only_valid_row(*records: dict[str, Any]) -> dict[str, Any]:
    result = validate_physics(table(*records), NOW)
    assert result.rejected.num_rows == 0
    [row] = result.valid.to_pylist()
    return row


def rejected_rows(*records: dict[str, Any]) -> list[dict[str, Any]]:
    result = validate_physics(table(*records), NOW)
    assert result.valid.num_rows == 0
    return result.rejected.to_pylist()


class TestGeometry:
    def test_iss(self) -> None:
        row = only_valid_row(record())

        assert row["semi_major_axis_km"] == pytest.approx(6794.563, abs=0.01)
        assert row["perigee_km"] == pytest.approx(413.458, abs=0.01)
        assert row["apogee_km"] == pytest.approx(419.398, abs=0.01)
        assert row["period_min"] == pytest.approx(92.897, abs=0.001)
        assert row["regime"] == "LEO"
        assert row["element_age_h"] == pytest.approx(6.0)
        assert not any(
            row[f] for f in ("reentering", "stale", "future_epoch", "bstar_out_of_range")
        )

    @pytest.mark.parametrize(
        ("mean_motion", "eccentricity", "regime"),
        [
            (1.00271, 0.0002, "GEO"),
            (2.00563, 0.005, "MEO"),  # GPS
            (2.00614, 0.72, "HEO"),  # Molniya
            (15.50103472, 0.0004371, "LEO"),
        ],
    )
    def test_regimes(self, mean_motion: float, eccentricity: float, regime: str) -> None:
        row = only_valid_row(record(MEAN_MOTION=mean_motion, ECCENTRICITY=eccentricity))

        assert row["regime"] == regime

    def test_semi_major_axis_geostationary(self) -> None:
        [a] = semi_major_axis_km(np.array([1.00271]))

        assert a == pytest.approx(42164.965, abs=0.01)


class TestRejections:
    @pytest.mark.chaos("CH-3")
    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"ECCENTRICITY": 1.2}, "eccentricity outside [0, 1)"),  # CH-3
            ({"ECCENTRICITY": -0.01}, "eccentricity outside [0, 1)"),
            ({"INCLINATION": 180.5}, "inclination outside [0, 180]"),
            ({"INCLINATION": -1.0}, "inclination outside [0, 180]"),
            ({"MEAN_MOTION": 0.0}, "mean motion not positive"),
            ({"MEAN_MOTION": -15.5}, "mean motion not positive"),
        ],
    )
    def test_dq03_bounds(self, overrides: dict[str, Any], reason: str) -> None:
        [row] = rejected_rows(record(**overrides))

        assert row["check"] == "DQ-03"
        assert row["reason"] == reason

    def test_dq03_non_finite(self) -> None:
        [row] = rejected_rows(record(BSTAR=float("nan")))

        assert row["check"] == "DQ-03"
        assert row["reason"] == "non-finite element value"

    def test_dq03_reports_every_failed_bound(self) -> None:
        [row] = rejected_rows(record(ECCENTRICITY=1.5, INCLINATION=200.0))

        assert row["reason"] == "eccentricity outside [0, 1); inclination outside [0, 180]"

    def test_dq05_orbit_through_the_earth(self) -> None:
        [row] = rejected_rows(record(MEAN_MOTION=17.5, ECCENTRICITY=0.0))

        assert row["check"] == "DQ-05"
        assert row["reason"] == "perigee inside the Earth"

    def test_rejected_rows_keep_their_identity(self) -> None:
        [row] = rejected_rows(record(NORAD_CAT_ID=100123, ELEMENT_SET_NO=7, ECCENTRICITY=1.2))

        assert (row["norad_id"], row["element_set_no"]) == (100123, 7)
        assert row["snapshot_ts"] == NOW


class TestFlags:
    def test_dq04_reentering(self) -> None:
        row = only_valid_row(record(MEAN_MOTION=16.70, ECCENTRICITY=0.0))

        assert row["perigee_km"] < 100
        assert row["reentering"]

    def test_dq04_low_but_not_reentering(self) -> None:
        assert not only_valid_row(record(MEAN_MOTION=16.10))["reentering"]

    @pytest.mark.parametrize(("age_days", "stale"), [(29, False), (31, True)])
    def test_dq06_stale(self, age_days: int, stale: bool) -> None:
        epoch = (NOW - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%S")

        assert only_valid_row(omm_record(EPOCH=epoch))["stale"] is stale

    def test_future_epoch(self) -> None:
        epoch = (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")

        assert only_valid_row(omm_record(EPOCH=epoch))["future_epoch"]

    @pytest.mark.parametrize(("bstar", "flagged"), [(0.0001, False), (-0.3, False), (0.8, True)])
    def test_dq07_bstar(self, bstar: float, flagged: bool) -> None:
        assert only_valid_row(record(BSTAR=bstar))["bstar_out_of_range"] is flagged


def test_mixed_batch_is_split_without_losing_rows() -> None:
    batch = table(
        record(NORAD_CAT_ID=1),
        record(NORAD_CAT_ID=2, ECCENTRICITY=1.2),
        record(NORAD_CAT_ID=3, MEAN_MOTION=17.5, ECCENTRICITY=0.0),
        record(NORAD_CAT_ID=100123),
    )

    result = validate_physics(batch, NOW)

    assert result.valid.column("norad_id").to_pylist() == [1, 100123]
    assert result.rejected.column("norad_id").to_pylist() == [2, 3]
    assert result.valid.schema == VALIDATED_SCHEMA
    assert result.rejected.schema == REJECTED_SCHEMA


def test_empty_table() -> None:
    result = validate_physics(table(), NOW)

    assert result.valid.num_rows == 0
    assert result.rejected.num_rows == 0
    assert result.valid.schema == VALIDATED_SCHEMA


def test_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        validate_physics(table(), datetime(2026, 11, 29))  # noqa: DTZ001


def test_real_celestrak_payload_is_physically_valid() -> None:
    fixture = Path(__file__).parent / "fixtures" / "celestrak" / "last-30-days.json"
    elements = parse_omm(load_omm_json(fixture.read_bytes()), source="celestrak", snapshot_ts=NOW)

    result = validate_physics(elements.table, NOW)

    assert result.rejected.to_pylist() == []
    assert result.valid.num_rows == elements.table.num_rows
