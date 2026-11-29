"""Unit tests for OMM parsing, deduplication and the TLE guard (FR-CAT3, FR-CAT4)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pyarrow as pa
import pytest

from ingest.omm import (
    SCHEMA,
    TleInputError,
    count_six_digit,
    deduplicate,
    load_omm_json,
    parse_omm,
)

SNAPSHOT = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def celestrak_record(**overrides: Any) -> dict[str, Any]:
    """An OMM record as CelesTrak serves it: numbers as JSON numbers."""
    record: dict[str, Any] = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "EPOCH": "2026-11-28T12:34:56.789216",
        "MEAN_MOTION": 15.50103472,
        "ECCENTRICITY": 0.0004371,
        "INCLINATION": 51.6416,
        "RA_OF_ASC_NODE": 247.4627,
        "ARG_OF_PERICENTER": 130.536,
        "MEAN_ANOMALY": 325.0288,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": 25544,
        "ELEMENT_SET_NO": 999,
        "REV_AT_EPOCH": 49123,
        "BSTAR": 0.0001027,
        "MEAN_MOTION_DOT": 0.00016717,
        "MEAN_MOTION_DDOT": 0,
    }
    record.update(overrides)
    return record


def spacetrack_record(**overrides: Any) -> dict[str, Any]:
    """The same record as Space-Track serves it: every value a string, extra keys."""
    record: dict[str, Any] = {key: str(value) for key, value in celestrak_record().items()}
    record |= {"CCSDS_OMM_VERS": "3.0", "TLE_LINE1": "ignored", "DECAY_DATE": None}
    record.update(overrides)
    return record


def parse(records: list[dict[str, Any]]) -> pa.Table:
    result = parse_omm(records, source="celestrak", snapshot_ts=SNAPSHOT)
    assert result.rejected == []
    return result.table


class TestParse:
    def test_celestrak_record(self) -> None:
        table = parse([celestrak_record()])

        assert table.schema == SCHEMA
        row = table.to_pylist()[0]
        assert row["norad_id"] == 25544
        assert row["intl_designator"] == "1998-067A"
        assert row["epoch"] == datetime(2026, 11, 28, 12, 34, 56, 789216, tzinfo=UTC)
        assert row["raan"] == pytest.approx(247.4627)
        assert row["source"] == "celestrak"
        assert row["snapshot_ts"] == SNAPSHOT

    def test_spacetrack_strings_parse_to_same_values(self) -> None:
        from_celestrak = parse([celestrak_record()]).drop(["source"])
        from_spacetrack = parse([spacetrack_record()]).drop(["source"])

        assert from_spacetrack.equals(from_celestrak)

    def test_six_digit_catalog_number_is_int64(self) -> None:
        table = parse([celestrak_record(NORAD_CAT_ID=100123, OBJECT_ID="2026-150A")])

        assert table.schema.field("norad_id").type == pa.int64()
        assert table.column("norad_id").to_pylist() == [100123]

    def test_epoch_with_offset_is_normalised_to_utc(self) -> None:
        table = parse([celestrak_record(EPOCH="2026-11-28T14:34:56+02:00")])

        assert table.column("epoch").to_pylist() == [datetime(2026, 11, 28, 12, 34, 56, tzinfo=UTC)]

    def test_invalid_records_are_rejected_not_fatal(self) -> None:
        missing_motion = celestrak_record(NORAD_CAT_ID=1)
        del missing_motion["MEAN_MOTION"]
        records = [
            celestrak_record(),
            missing_motion,
            celestrak_record(NORAD_CAT_ID=0),
            celestrak_record(NORAD_CAT_ID=3, ECCENTRICITY="not-a-number"),
        ]

        result = parse_omm(records, source="celestrak", snapshot_ts=SNAPSHOT)

        assert result.table.column("norad_id").to_pylist() == [25544]
        assert [(r.index, r.norad_id) for r in result.rejected] == [(1, 1), (2, 0), (3, 3)]
        assert "MEAN_MOTION" in result.rejected[0].reason
        assert "NORAD_CAT_ID" in result.rejected[1].reason
        assert "ECCENTRICITY" in result.rejected[2].reason

    def test_empty_input_gives_empty_table_with_schema(self) -> None:
        table = parse([])

        assert table.num_rows == 0
        assert table.schema == SCHEMA

    def test_naive_snapshot_ts_is_refused(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            parse_omm([], source="celestrak", snapshot_ts=datetime(2026, 11, 29))  # noqa: DTZ001


class TestLoadJson:
    def test_accepts_omm_array(self) -> None:
        payload = json.dumps([celestrak_record()]).encode()

        assert load_omm_json(payload)[0]["NORAD_CAT_ID"] == 25544

    def test_rejects_tle_text(self) -> None:
        tle = (
            "ISS (ZARYA)\n"
            "1 25544U 98067A   26332.52426840  .00016717  00000+0  10270-3 0  9993\n"
            "2 25544  51.6416 247.4627 0004371 130.5360 325.0288 15.50103472491234\n"
        )

        with pytest.raises(TleInputError):
            load_omm_json(tle)

    @pytest.mark.parametrize("payload", ['{"NORAD_CAT_ID": 1}', "[1, 2]"])
    def test_rejects_non_array_payloads(self, payload: str) -> None:
        with pytest.raises(ValueError, match="JSON array"):
            load_omm_json(payload)


class TestDeduplicate:
    def test_keeps_highest_element_set_per_object_and_epoch(self) -> None:
        table = parse(
            [
                celestrak_record(ELEMENT_SET_NO=998, MEAN_MOTION=15.1),
                celestrak_record(ELEMENT_SET_NO=999, MEAN_MOTION=15.2),
                celestrak_record(EPOCH="2026-11-29T00:00:00", ELEMENT_SET_NO=5),
                celestrak_record(NORAD_CAT_ID=100123, ELEMENT_SET_NO=1),
            ]
        )

        out = deduplicate(table)

        assert out.select(["norad_id", "element_set_no"]).to_pylist() == [
            {"norad_id": 25544, "element_set_no": 999},
            {"norad_id": 25544, "element_set_no": 5},
            {"norad_id": 100123, "element_set_no": 1},
        ]
        assert out.column("mean_motion").to_pylist()[0] == pytest.approx(15.2)

    def test_exact_duplicates_collapse(self) -> None:
        table = parse([celestrak_record(), celestrak_record()])

        assert deduplicate(table).num_rows == 1

    def test_is_idempotent(self) -> None:
        table = parse([celestrak_record(), celestrak_record(ELEMENT_SET_NO=1)])

        once = deduplicate(table)

        assert deduplicate(once).equals(once)

    def test_empty_table(self) -> None:
        assert deduplicate(parse([])).num_rows == 0


def test_count_six_digit() -> None:
    table = parse(
        [
            celestrak_record(NORAD_CAT_ID=25544),
            celestrak_record(NORAD_CAT_ID=99999),
            celestrak_record(NORAD_CAT_ID=100000),
            celestrak_record(NORAD_CAT_ID=123456),
        ]
    )

    assert count_six_digit(table) == 2
