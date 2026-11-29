"""Unit tests for silver parsing, partitioning, merging and quarantine (no lakeFS needed)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pyarrow as pa

from ingest.celestrak import Fetched
from ingest.omm import SCHEMA, parse_omm
from ingest.silver import (
    QUARANTINE_SCHEMA,
    from_parquet,
    merge_partition,
    parse_snapshot,
    partition_path,
    quarantine_path,
    split_by_epoch_date,
    to_parquet,
)
from tests.factories import omm_record

T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


def fetched(records: list[dict[str, Any]] | None = None, body: bytes | None = None) -> Fetched:
    payload = body if body is not None else json.dumps(records or []).encode()
    return Fetched("stations", "https://celestrak.org/x", payload, T0, None, None)


def elements(*records: dict[str, Any], snapshot_ts: datetime = T0) -> pa.Table:
    return parse_omm(list(records), source="celestrak", snapshot_ts=snapshot_ts).table


def test_paths() -> None:
    assert (
        partition_path(date(2026, 11, 28))
        == "silver/gp_elements/epoch_date=2026-11-28/data.parquet"
    )
    assert (
        quarantine_path("stations", fetched())
        == "silver/gp_quarantine/stations/20261129T093000Z.parquet"
    )


def test_parse_snapshot_good_records() -> None:
    parsed = parse_snapshot(fetched([omm_record(), omm_record(NORAD_CAT_ID=100123)]))

    assert parsed.elements.num_rows == 2
    assert parsed.elements.schema == SCHEMA
    assert parsed.quarantine.num_rows == 0
    assert parsed.quarantine.schema == QUARANTINE_SCHEMA


def test_parse_snapshot_quarantines_bad_records_with_raw_json() -> None:
    bad = omm_record(NORAD_CAT_ID=100124, ECCENTRICITY="oops")

    parsed = parse_snapshot(fetched([omm_record(), bad]))

    assert parsed.elements.column("norad_id").to_pylist() == [25544]
    [row] = parsed.quarantine.to_pylist()
    assert row["group"] == "stations"
    assert row["stage"] == "parse"
    assert row["record_index"] == 1
    assert row["norad_id"] == "100124"
    assert "ECCENTRICITY" in row["reason"]
    assert json.loads(row["raw"])["ECCENTRICITY"] == "oops"


def test_parse_snapshot_quarantines_an_unreadable_payload() -> None:
    parsed = parse_snapshot(fetched(body=b"<html>maintenance</html>"))

    assert parsed.elements.num_rows == 0
    [row] = parsed.quarantine.to_pylist()
    assert row["record_index"] == -1
    assert row["raw"] is None
    assert row["reason"].startswith("payload:")


def test_parse_snapshot_quarantines_tle_payload() -> None:
    tle = (
        b"ISS (ZARYA)\n"
        b"1 25544U 98067A   26332.52426840  .00016717  00000+0  10270-3 0  9993\n"
        b"2 25544  51.6416 247.4627 0004371 130.5360 325.0288 15.50103472491234\n"
    )

    [row] = parse_snapshot(fetched(body=tle)).quarantine.to_pylist()

    assert "TLE" in row["reason"]


def test_split_by_epoch_date() -> None:
    table = elements(
        omm_record(EPOCH="2026-11-28T23:59:59"),
        omm_record(NORAD_CAT_ID=2, EPOCH="2026-11-29T00:00:00"),
        omm_record(NORAD_CAT_ID=3, EPOCH="2026-11-28T01:00:00"),
    )

    parts = split_by_epoch_date(table)

    assert list(parts) == [date(2026, 11, 28), date(2026, 11, 29)]
    assert set(parts[date(2026, 11, 28)].column("norad_id").to_pylist()) == {3, 25544}
    assert parts[date(2026, 11, 29)].column("norad_id").to_pylist() == [2]
    assert split_by_epoch_date(elements()) == {}


def test_merge_keeps_first_seen_snapshot_for_repeated_element_set() -> None:
    existing = elements(omm_record(), snapshot_ts=T0)
    repeat = elements(omm_record(), snapshot_ts=T0 + timedelta(hours=2))

    merged = merge_partition(existing, repeat)

    assert merged.num_rows == 1
    assert merged.column("snapshot_ts").to_pylist() == [T0]


def test_merge_prefers_higher_element_set_and_adds_new_epochs() -> None:
    existing = elements(omm_record(ELEMENT_SET_NO=998))
    new = elements(
        omm_record(ELEMENT_SET_NO=999, MEAN_MOTION=15.6),
        omm_record(EPOCH="2026-11-28T18:00:00", ELEMENT_SET_NO=1),
    )

    merged = merge_partition(existing, new)

    assert merged.select(["element_set_no"]).column(0).to_pylist() == [999, 1]
    assert merged.column("mean_motion").to_pylist()[0] == 15.6


def test_merge_without_existing_partition_dedups_new_rows() -> None:
    new = elements(omm_record(), omm_record())

    assert merge_partition(None, new).num_rows == 1


def test_parquet_roundtrip_keeps_schema() -> None:
    table = elements(omm_record(NORAD_CAT_ID=100123))

    assert from_parquet(to_parquet(table), SCHEMA).equals(table)
