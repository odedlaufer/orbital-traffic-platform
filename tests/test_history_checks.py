"""History loading without a lake: monthly partitions and the DQ-01 / DQ-08 checks."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from ingest.history_lake import month_path, split_by_month
from ingest.omm import parse_omm
from tests.factories import omm_record
from validate.checks import CheckResult, HistoryResponse, Severity, check_history_payloads

NOW = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)
QUERY = HistoryResponse("r", frozenset({1, 2}), date(2024, 12, 1), date(2025, 6, 1))


def record(norad_id: int, epoch: str = "2025-01-05T00:00:00") -> dict[str, Any]:
    return omm_record(NORAD_CAT_ID=str(norad_id), EPOCH=epoch)


def check(*bodies: bytes) -> tuple[CheckResult, CheckResult]:
    dq01, dq08 = check_history_payloads((QUERY, body) for body in bodies)
    return dq01, dq08


def test_months_are_split_in_utc_across_a_year_end() -> None:
    epochs = ["2024-12-31T23:59:59", "2025-01-01T00:00:00", "2025-01-31T12:00:00"]
    records = [record(i, epoch) for i, epoch in enumerate(epochs, start=1)]
    table = parse_omm(records, source="spacetrack", snapshot_ts=NOW).table

    months = split_by_month(table)

    assert {m: t.column("norad_id").to_pylist() for m, t in months.items()} == {
        date(2024, 12, 1): [1],
        date(2025, 1, 1): [2, 3],
    }
    assert month_path(date(2024, 12, 1)) == "silver/gp_history/epoch_month=2024-12/data.parquet"
    assert split_by_month(table.slice(0, 0)) == {}


def test_matching_response_passes() -> None:
    edge = "2025-06-01T00:00:00"  # the range includes its end date
    dq01, dq08 = check(json.dumps([record(1), record(2, edge)]).encode())

    assert dq01.passed, dq01.detail
    assert dq08.passed


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (b"<html>", "unreadable"),
        (json.dumps([{"NORAD_CAT_ID": "1"}]).encode(), "unreadable"),
        (json.dumps([record(3)]).encode(), "not asked for"),
        (json.dumps([record(1, "2025-06-02T00:00:00")]).encode(), "epochs outside"),
        (json.dumps([record(1, "2024-11-30T23:59:59")]).encode(), "epochs outside"),
    ],
)
def test_response_that_does_not_match_its_query_blocks(body: bytes, problem: str) -> None:
    dq01, _ = check(json.dumps([record(1)]).encode(), body)

    assert (dq01.passed, dq01.severity) == (False, Severity.BLOCK)
    assert problem in dq01.detail


def test_nothing_returned_at_all_blocks() -> None:
    dq01, _ = check(b"[]")

    assert not dq01.passed


def test_objects_without_history_are_listed_as_a_warning() -> None:
    _, dq08 = check(json.dumps([record(1)]).encode(), b"[]")

    assert (dq08.passed, dq08.severity) == (False, Severity.WARN)
    assert dq08.detail == "1 of 2 objects have no history: 2"
