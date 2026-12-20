"""Check screening results and merge them into main (FR-SCR6, FR-WAP4, DQ-10, DQ-11).

One run writes to its own `screen-*` branch, created from the commit whose catalog it screened:

- `gold/conjunctions/catalog={snapshot}/data.parquet`: every approach within the reported distance,
  with the kind of pair (screening/pairs.py);
- `gold/conjunction_stats/catalog={snapshot}/data.parquet`: passes by look-ahead and kind of pair;
- `gold/screening_runs/catalog={snapshot}/data.parquet`: one row on inputs, settings and runtime;
- `_reports/screening/{run_id}.json`: the checks.

If a check fails the branch is kept for inspection and main does not change. Screening the same
catalog snapshot again replaces its result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import lakefs
import pyarrow as pa
import pyarrow.compute as pc

from analytics.population import Inputs
from ingest.bronze import JSON, snapshot_id
from ingest.lake import put_object
from ingest.silver import PARQUET, to_parquet
from screening import tables
from screening.engine import Settings
from screening.pairs import SQL_DIR
from screening.parallel import Screening
from validate.checks import CheckResult, Severity, ValidationReport

STATS_SQL = SQL_DIR / "conjunction_stats.sql"
CO_ORBITING_KMS = 0.1  # docked or flying in formation, not passing by
SUBJECT = "conjunctions"


@dataclass(frozen=True)
class Published:
    run_id: str
    stats: pa.Table
    report: ValidationReport
    merge_commit: str | None  # None: blocked, the branch is kept


def table_path(table: str, inputs: Inputs) -> str:
    return tables.table_path(table, inputs.gp_snapshot)


def screened_before(ref: lakefs.Reference, inputs: Inputs) -> bool:
    return ref.object(table_path("screening_runs", inputs)).exists()


# ---------------------------------------------------------------- checks


def check_conjunctions(
    conjunctions: pa.Table, settings: Settings, screened_ids: pa.ChunkedArray[Any]
) -> list[CheckResult]:
    """DQ-10 (distance, time and objects are plausible) and DQ-11 (no pair listed twice)."""
    primary, secondary = conjunctions.column("primary_id"), conjunctions.column("secondary_id")
    tca = conjunctions.column("tca")
    end = settings.start + timedelta(hours=settings.hours)
    problems = {
        "too far apart": pc.greater(conjunctions.column("miss_km"), pa.scalar(settings.report_km)),
        "outside the horizon": pc.or_(
            pc.less(tca, pa.scalar(settings.start, tca.type)),
            pc.greater(tca, pa.scalar(end, tca.type)),
        ),
        "with an object that was not screened": pc.invert(
            pc.and_(
                pc.is_in(primary, value_set=screened_ids),
                pc.is_in(secondary, value_set=screened_ids),
            )
        ),
    }
    counts = {name: conjunctions.filter(mask).num_rows for name, mask in problems.items()}
    found = [f"{count} {name}" for name, count in counts.items() if count]

    reversed_pairs = conjunctions.filter(pc.greater_equal(primary, secondary)).num_rows
    distinct = conjunctions.group_by(["primary_id", "secondary_id", "tca"]).aggregate([]).num_rows
    repeated = conjunctions.num_rows - distinct
    return [
        CheckResult(
            "DQ-10",
            Severity.BLOCK,
            not found,
            SUBJECT,
            f"{conjunctions.num_rows} approaches" + (f"; {', '.join(found)}" if found else ""),
        ),
        CheckResult(
            "DQ-11",
            Severity.BLOCK,
            reversed_pairs == 0 and repeated == 0,
            SUBJECT,
            f"{reversed_pairs} pairs in the wrong order, {repeated} listed twice",
        ),
    ]


# ---------------------------------------------------------------- tables


def conjunction_stats(conjunctions: pa.Table, settings: Settings, run_id: str) -> pa.Table:
    with duckdb.connect() as con:
        con.register("conjunctions", conjunctions)
        table: pa.Table = con.sql(
            STATS_SQL.read_text(),
            params={
                "start": settings.start,
                "run_id": run_id,
                "co_orbiting_kms": CO_ORBITING_KMS,
            },
        ).to_arrow_table()
        return table


def run_row(result: Screening, settings: Settings, inputs: Inputs, run_id: str) -> pa.Table:
    """What is needed to repeat the run and to follow its runtime."""
    return pa.Table.from_pylist(
        [
            {
                "run_id": run_id,
                "gp_snapshot": inputs.gp_snapshot,
                "source_commit": inputs.commit_id,
                "start": settings.start,
                "hours": settings.hours,
                "step_s": settings.step_s,
                "report_km": settings.report_km,
                "margin_km": settings.margin_km,
                "objects": result.objects,
                "pairs_searched": result.counts.pairs,
                "candidates": result.counts.candidates,
                "lost_objects": result.counts.lost_objects,
                "approaches": result.conjunctions.num_rows,
                "workers": result.workers,
                "seconds": result.seconds,
                "worker_peak_mb": result.worker_peak_mb,
            }
        ]
    )


# ---------------------------------------------------------------- publish


def publish(
    repo: lakefs.Repository,
    inputs: Inputs,
    settings: Settings,
    result: Screening,
    *,
    now: datetime | None = None,
    default_branch: str = "main",
) -> Published:
    """Write the results to a branch, check them, and merge if every check passes."""
    now = now or datetime.now(UTC)
    run_id = f"screen-{snapshot_id(now)}"
    conjunctions = result.conjunctions.append_column(
        "run_id", pa.array([run_id] * result.conjunctions.num_rows, pa.string())
    )
    stats = conjunction_stats(result.conjunctions, settings, run_id)
    report = ValidationReport(
        run_id=run_id,
        base_ref=inputs.commit_id,
        checked_at=now,
        results=check_conjunctions(
            result.conjunctions, settings, inputs.elements.column("norad_id")
        ),
    )

    branch = repo.branch(run_id).create(source_reference=inputs.commit_id)
    tables = {
        "conjunctions": conjunctions,
        "conjunction_stats": stats,
        "screening_runs": run_row(result, settings, inputs, run_id),
    }
    for name, table in tables.items():
        put_object(branch, table_path(name, inputs), to_parquet(table), PARQUET)
    put_object(branch, f"_reports/screening/{run_id}.json", report.to_json(), JSON)
    metadata = {
        "run_id": run_id,
        "source_commit": inputs.commit_id,
        "gp_snapshot": inputs.gp_snapshot,
        "checks": report.summary(),
    }
    message = f"{conjunctions.num_rows} approaches, catalog {inputs.gp_snapshot}"
    branch.commit(message=f"screen({run_id}): {message}", metadata=metadata)
    if not report.passed:
        return Published(run_id, stats, report, None)
    merge_commit = branch.merge_into(
        repo.branch(default_branch), message=f"publish({run_id}): {message}", metadata=metadata
    )
    branch.delete()
    return Published(run_id, stats, report, merge_commit)
