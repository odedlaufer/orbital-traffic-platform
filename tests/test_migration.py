"""Migration report (FR-CAT6): Alpha-5 encoding and the 6-digit object list."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pyarrow as pa
import pytest

from ingest.migration import Snapshot, alpha5, build_report
from ingest.omm import parse_omm
from tests.factories import omm_record

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("norad_id", "expected"),
    [
        (5, "00005"),
        (25544, "25544"),
        (99999, "99999"),
        (100000, "A0000"),
        (100123, "A0123"),
        (179999, "H9999"),
        (180000, "J0000"),  # I is skipped
        (230000, "P0000"),  # O is skipped
        (240000, "Q0000"),
        (339999, "Z9999"),
        (340000, None),
        (812345, None),
    ],
)
def test_alpha5(norad_id: int, expected: str | None) -> None:
    assert alpha5(norad_id) == expected


def elements(*ids: int) -> pa.Table:
    return parse_omm(
        [omm_record(NORAD_CAT_ID=i) for i in ids], source="test", snapshot_ts=NOW
    ).table


def report(table: pa.Table, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    built = build_report(table, Snapshot("run-2", "test", ["g"], NOW), previous)
    loaded: dict[str, Any] = json.loads(built.to_json())
    return loaded


def test_first_report_lists_six_digit_objects() -> None:
    r = report(elements(25544, 100123, 345678))

    assert (r["objects"], r["six_digit"], r["alpha5_only"], r["beyond_alpha5"]) == (3, 2, 1, 1)
    assert [m["norad_id"] for m in r["missed"]] == [100123, 345678]
    assert [m["alpha5"] for m in r["missed"]] == ["A0123", None]
    assert r["previous_six_digit"] is None
    assert r["new_six_digit"] == []


def test_change_since_previous_report() -> None:
    previous = report(elements(25544, 100123, 100200))
    previous["run_id"] = "run-1"

    r = report(elements(25544, 100123, 100300, 100301), previous)

    assert r["previous_run_id"] == "run-1"
    assert r["previous_six_digit"] == 2
    assert r["new_six_digit"] == [100300, 100301]
    assert r["gone_six_digit"] == [100200]


def test_repeated_epochs_count_once() -> None:
    table = parse_omm(
        [
            omm_record(NORAD_CAT_ID=100123, EPOCH="2026-11-28T00:00:00"),
            omm_record(NORAD_CAT_ID=100123, EPOCH="2026-11-29T00:00:00"),
        ],
        source="test",
        snapshot_ts=NOW,
    ).table

    assert report(table)["six_digit"] == 1
