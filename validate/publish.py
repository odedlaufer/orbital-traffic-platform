"""Write-audit-publish for ingest branches (FR-WAP1 to FR-WAP3, ADR-0003).

`audit_and_publish` takes an ingest branch through the full gate:

1. **Physics** (DQ-03/05): every silver partition the branch touched is re-checked; rows that
   cannot be an orbit are removed from silver and written to
   `silver/gp_quarantine/physics/{run_id}.parquet`. The merge still proceeds (CH-3).
2. **Run-level checks** (DQ-01, DQ-02, DQ-08, DQ-09) via `validate.checks`.
3. **Report**: written to `_reports/validation/{run_id}.json` and committed on the branch, so
   every decision is stored in the lake next to the data it judged.
4. **Publish**: if no blocking check failed, the branch is merged into main with the run id and
   check summary in the merge commit's message and metadata. Otherwise, or if main changed in a
   conflicting way, the branch is kept unmerged for inspection.
5. **Announce**: after a merge that changed the live GP elements, `notify` receives a
   `catalog.merged` event with the merge commit (the CLI sends it to NATS JetStream). SATCAT and
   history merges announce nothing. A failed announcement does not undo the merge; it is reported
   so the event can be re-emitted.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import lakefs
import pyarrow as pa
from lakefs.exceptions import ConflictException

from ingest.history_lake import SILVER_HISTORY_PREFIX
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client, put_object
from ingest.omm import SCHEMA
from ingest.silver import PARQUET, SILVER_GP_PREFIX, from_parquet, to_parquet
from validate.checks import (
    CheckResult,
    Severity,
    ValidationReport,
    changed_objects,
    latest_ingest_branch,
    validate_ingest_branch,
)
from validate.events import CatalogMerged, Emitted, emit
from validate.physics import REJECTED_SCHEMA, validate_physics

REPORT_PREFIX = "_reports/validation"
PHYSICS_QUARANTINE_PREFIX = "silver/gp_quarantine/physics"
FLAG_COLUMNS = ("reentering", "stale", "future_epoch", "bstar_out_of_range")
HISTORY_FLAG_COLUMNS = ("reentering", "bstar_out_of_range")  # age means nothing for history


@dataclass(frozen=True)
class PhysicsApplied:
    partitions: list[str]
    rows_checked: int
    rejected: int
    quarantine_path: str | None
    flags: dict[str, int] = field(default_factory=dict)

    @property
    def touches_live_catalog(self) -> bool:
        return any(path.startswith(f"{SILVER_GP_PREFIX}/") for path in self.partitions)


@dataclass(frozen=True)
class PublishResult:
    branch: str
    report: ValidationReport
    physics: PhysicsApplied
    report_path: str
    merged: bool
    merge_commit: str | None = None
    blocked_reason: str | None = None
    event: CatalogMerged | None = None
    event_error: str | None = None


def report_path(run_id: str) -> str:
    return f"{REPORT_PREFIX}/{run_id}.json"


def apply_physics(
    main: lakefs.Branch, branch: lakefs.Branch, run_id: str, now: datetime
) -> PhysicsApplied:
    """Re-check touched silver partitions; move physically impossible rows to quarantine."""
    paths = [
        p
        for prefix in (SILVER_GP_PREFIX, SILVER_HISTORY_PREFIX)
        for p in changed_objects(main, branch, f"{prefix}/")
        if p.endswith("/data.parquet")
    ]
    rejected_tables: list[pa.Table] = []
    flags = dict.fromkeys(FLAG_COLUMNS, 0)
    rows_checked = 0
    for path in paths:
        table = from_parquet(get_object(branch, path), SCHEMA)
        rows_checked += table.num_rows
        result = validate_physics(table, now)
        history = path.startswith(f"{SILVER_HISTORY_PREFIX}/")
        for flag in HISTORY_FLAG_COLUMNS if history else FLAG_COLUMNS:
            flags[flag] += sum(1 for value in result.valid.column(flag).to_pylist() if value)
        if result.rejected.num_rows:
            rejected_tables.append(result.rejected)
            cleaned = result.valid.select(SCHEMA.names).cast(SCHEMA)
            put_object(branch, path, to_parquet(cleaned), PARQUET)

    quarantine: str | None = None
    rejected = sum(t.num_rows for t in rejected_tables)
    if rejected:
        quarantine = f"{PHYSICS_QUARANTINE_PREFIX}/{run_id}.parquet"
        combined = pa.concat_tables([REJECTED_SCHEMA.empty_table(), *rejected_tables])
        put_object(branch, quarantine, to_parquet(combined), PARQUET)
    return PhysicsApplied(paths, rows_checked, rejected, quarantine, flags)


def physics_result(applied: PhysicsApplied) -> CheckResult:
    """DQ-03/05 summary for the report: rejections are quarantined, so this only warns."""
    flagged = ", ".join(f"{name}={count}" for name, count in applied.flags.items() if count)
    return CheckResult(
        check="DQ-03/05",
        severity=Severity.WARN,
        passed=applied.rejected == 0,
        subject="silver",
        detail=(
            f"{applied.rejected} of {applied.rows_checked} rows quarantined"
            + (f" -> {applied.quarantine_path}" if applied.quarantine_path else "")
            + (f"; flags: {flagged}" if flagged else "")
        ),
        observed={
            "rows_checked": applied.rows_checked,
            "rejected": applied.rejected,
            "flags": applied.flags,
        },
    )


def audit_and_publish(
    repo: lakefs.Repository,
    branch_id: str,
    *,
    default_branch: str = "main",
    now: datetime | None = None,
    notify: Callable[[CatalogMerged], Emitted] | None = None,
) -> PublishResult:
    checked_at = now or datetime.now(UTC)
    main = repo.branch(default_branch)
    branch = repo.branch(branch_id)

    physics = apply_physics(main, branch, branch_id, checked_at)
    checks = validate_ingest_branch(repo, branch_id, default_branch=default_branch, now=checked_at)
    physics_results = [physics_result(physics)] if physics.partitions else []
    report = replace(checks, results=[*physics_results, *checks.results])

    path = report_path(branch_id)
    verdict = "passed" if report.passed else "blocked"
    put_object(branch, path, report.to_json(), "application/json")
    branch.commit(
        message=f"audit({branch_id}): {verdict}; {report.summary()}",
        metadata={
            "run_id": branch_id,
            "passed": str(report.passed).lower(),
            "blocking_failures": str(len(report.blocking_failures)),
            "warnings": str(len(report.warnings)),
            "physics_rejected": str(physics.rejected),
        },
    )

    if not report.passed:
        reason = "; ".join(f"{r.check} {r.subject}: {r.detail}" for r in report.blocking_failures)
        return PublishResult(branch_id, report, physics, path, merged=False, blocked_reason=reason)

    try:
        merge_commit = branch.merge_into(
            main,
            message=f"publish({branch_id}): {report.summary()}",
            metadata={
                "run_id": branch_id,
                "checks": report.summary(),
                "physics_rejected": str(physics.rejected),
                "report": path,
            },
        )
    except ConflictException as exc:
        return PublishResult(
            branch_id,
            report,
            physics,
            path,
            merged=False,
            blocked_reason=f"merge conflict with {default_branch}; re-run the ingest ({exc})",
        )
    # Only changes to the live catalog affect screening; SATCAT and history announce nothing.
    event = (
        CatalogMerged(
            run_id=branch_id,
            repository=repo.id,
            branch=branch_id,
            merge_commit=merge_commit,
            merged_at=checked_at.isoformat(),
            checks=report.summary(),
            report=path,
        )
        if physics.touches_live_catalog
        else None
    )
    event_error: str | None = None
    if notify is not None and event is not None:
        try:
            notify(event)
        except Exception as exc:  # any transport failure is reported, not raised
            event_error = f"{type(exc).__name__}: {exc}"
    return PublishResult(
        branch_id,
        report,
        physics,
        path,
        merged=True,
        merge_commit=merge_commit,
        event=event,
        event_error=event_error,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validate.publish", description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--branch")
    target.add_argument("--latest", action="store_true", help="newest ingest-* branch")
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    branch_id = args.branch or latest_ingest_branch(repo)
    return print_publish(audit_and_publish(repo, branch_id, notify=emit))


def print_publish(result: PublishResult) -> int:
    """Print a publish result; return 0 merged, 1 blocked, 4 merged but event not sent."""
    branch_id = result.branch
    verdict = "MERGED" if result.merged else "BLOCKED"
    print(f"{branch_id}: {verdict} ({result.report.summary()})")
    for r in result.report.results:
        status = "ok  " if r.passed else ("FAIL" if r.severity is Severity.BLOCK else "warn")
        print(f"  {status} {r.check} {r.subject}: {r.detail}")
    print(f"  report {result.report_path}")
    if not result.merged:
        print(f"  NOT MERGED: {result.blocked_reason}")
        return 1
    print(f"  merged into main as {result.merge_commit}")
    if result.event_error:
        print(f"  EVENT NOT SENT: {result.event_error}")
        print(f"  re-emit with: python -m validate.events emit --run-id {branch_id}")
        return 4
    if result.event is not None:
        print(f"  announced catalog.merged for {branch_id}")
    else:
        print("  no catalog.merged: the live catalog did not change")
    return 0


if __name__ == "__main__":
    sys.exit(main())
