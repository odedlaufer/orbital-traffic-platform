"""Unit tests for the physics summary in the publish report."""

from __future__ import annotations

from validate.checks import Severity
from validate.publish import PhysicsApplied, physics_result, report_path


def test_report_path() -> None:
    assert (
        report_path("ingest-celestrak-20261129T093000Z")
        == "_reports/validation/ingest-celestrak-20261129T093000Z.json"
    )


def test_clean_physics_passes() -> None:
    result = physics_result(
        PhysicsApplied(["p"], rows_checked=181, rejected=0, quarantine_path=None, flags={})
    )

    assert result.passed
    assert result.severity is Severity.WARN
    assert result.detail == "0 of 181 rows quarantined"


def test_rejections_warn_and_name_the_quarantine_and_flags() -> None:
    result = physics_result(
        PhysicsApplied(
            ["p"],
            rows_checked=10,
            rejected=2,
            quarantine_path="silver/gp_quarantine/physics/run.parquet",
            flags={"reentering": 1, "stale": 0, "future_epoch": 0, "bstar_out_of_range": 3},
        )
    )

    assert not result.passed
    assert result.severity is Severity.WARN
    assert result.detail == (
        "2 of 10 rows quarantined -> silver/gp_quarantine/physics/run.parquet; "
        "flags: reentering=1, bstar_out_of_range=3"
    )
