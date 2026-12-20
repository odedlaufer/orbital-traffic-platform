"""Run-level checks DQ-01, DQ-02, DQ-08, DQ-09 and the validation report (no lakeFS needed)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pyarrow as pa
import pytest

from ingest.omm import parse_omm
from tests.factories import omm_record
from validate.checks import (
    CheckResult,
    Severity,
    ValidationReport,
    check_disappearances,
    check_payload,
    check_silver_expectations,
    check_six_digit,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def payload(count: int, start: int = 100_000) -> bytes:
    return json.dumps([omm_record(NORAD_CAT_ID=start + i) for i in range(count)]).encode()


def six_digit_ids(count: int) -> set[int]:
    return set(range(100_000, 100_000 + count))


def silver(*records: dict[str, Any]) -> pa.Table:
    return parse_omm(list(records), source="celestrak", snapshot_ts=NOW).table


class TestPayload:
    def test_unreadable_payload_blocks(self) -> None:
        [result] = check_payload("active", b"<html>busy</html>", None)

        assert (result.check, result.severity, result.passed) == ("DQ-01", Severity.BLOCK, False)
        assert result.detail.startswith("unreadable payload")

    def test_empty_array_blocks(self) -> None:
        [result] = check_payload("active", b"[]", None)

        assert not result.passed
        assert result.detail == "payload is an empty array"

    def test_first_snapshot_passes_without_count_check(self) -> None:
        [result] = check_payload("active", payload(10), None)

        assert result.passed
        assert result.observed == {"records": 10}

    @pytest.mark.parametrize(
        ("count", "passed"), [(95, True), (105, True), (94, False), (106, False)]
    )
    def test_count_within_five_percent(self, count: int, passed: bool) -> None:
        [result] = check_payload("active", payload(count), payload(100))

        assert result.passed is passed
        assert result.observed["previous_records"] == 100

    @pytest.mark.chaos("CH-2")
    def test_half_the_objects_missing_blocks(self) -> None:  # CH-2
        [result] = check_payload("active", payload(50), payload(100))

        assert not result.passed
        assert "-50.0%" in result.detail


class TestDisappearances:
    def test_nothing_missing(self) -> None:
        result = check_disappearances("active", {1, 2, 3}, {1, 2})

        assert result.passed
        assert result.severity is Severity.WARN

    def test_missing_objects_are_listed(self) -> None:
        result = check_disappearances("active", {1}, {1, 2, 100123})

        assert not result.passed
        assert result.detail == "2 objects disappeared: 2, 100123"

    def test_long_lists_are_truncated(self) -> None:
        result = check_disappearances("active", set(), set(range(1, 61)))

        assert result.observed == {"missing": 60}
        assert result.detail.endswith("(+10 more)")


class TestSixDigit:
    def test_first_snapshot(self) -> None:
        assert check_six_digit("active", six_digit_ids(5), None).passed

    @pytest.mark.parametrize("current", [100, 101])
    def test_same_or_higher_count_passes(self, current: int) -> None:
        result = check_six_digit("active", six_digit_ids(current), six_digit_ids(100))

        assert result.passed
        assert "missing" not in result.detail

    def test_small_drop_warns_and_lists_the_missing_objects(self) -> None:
        result = check_six_digit("active", six_digit_ids(98), six_digit_ids(100), tolerance=0.05)

        assert (result.passed, result.severity) == (False, Severity.WARN)
        assert result.detail == ("98 six-digit objects vs 100 previously; missing: 100098, 100099")

    @pytest.mark.parametrize(("current", "severity"), [(95, Severity.WARN), (94, Severity.BLOCK)])
    def test_drop_beyond_the_tolerance_blocks(self, current: int, severity: Severity) -> None:
        result = check_six_digit(
            "active", six_digit_ids(current), six_digit_ids(100), tolerance=0.05
        )

        assert (result.passed, result.severity) == (False, severity)

    def test_any_drop_blocks_without_a_tolerance(self) -> None:
        result = check_six_digit("satcat", six_digit_ids(99), six_digit_ids(100))

        assert (result.passed, result.severity) == (False, Severity.BLOCK)

    def test_five_digit_objects_are_not_listed(self) -> None:
        previous = six_digit_ids(100) | {25544}
        result = check_six_digit("active", six_digit_ids(99), previous, tolerance=0.05)

        assert result.detail.endswith("missing: 100099")


class TestSilverExpectations:
    def test_valid_rows_pass(self) -> None:
        result = check_silver_expectations(silver(omm_record(), omm_record(NORAD_CAT_ID=100123)))

        assert result.passed, result.detail
        assert result.observed["rows"] == 2
        assert result.observed["failed"] == []

    def test_duplicate_object_and_epoch_fails(self) -> None:
        result = check_silver_expectations(silver(omm_record(), omm_record()))

        assert not result.passed
        assert result.observed["failed"] == ["expect_compound_columns_to_be_unique()"]

    def test_no_rows_passes(self) -> None:
        assert check_silver_expectations(silver()).passed


def test_report_passes_with_only_warnings() -> None:
    report = ValidationReport(
        run_id="ingest-celestrak-20261129T120000Z",
        base_ref="abc",
        checked_at=NOW,
        results=[
            CheckResult("DQ-01", Severity.BLOCK, True, "active", "ok"),
            CheckResult("DQ-08", Severity.WARN, False, "active", "2 objects disappeared"),
        ],
    )

    assert report.passed
    assert [r.check for r in report.warnings] == ["DQ-08"]
    assert report.summary() == "2 checks, 0 blocking failures, 1 warnings"
    as_json = json.loads(report.to_json())
    assert as_json["passed"] is True
    assert as_json["results"][1]["severity"] == "warn"


def test_report_blocks_on_any_blocking_failure() -> None:
    report = ValidationReport(
        run_id="r",
        base_ref="abc",
        checked_at=NOW,
        results=[CheckResult("DQ-09", Severity.BLOCK, False, "active", "dropped")],
    )

    assert not report.passed
    assert [r.check for r in report.blocking_failures] == ["DQ-09"]
