"""BM-4: does a longer step find the same approaches, and is it faster?

Repeats the comparison with the newest saved SOCRATES report for several step sizes, with the same
element sets and the same objects. Only events with the element sets of the report count. Nothing is
downloaded or published; the numbers are printed and written to `reports/data/step_sizes.csv`.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from analytics.population import AnalyticsError
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import from_parquet
from screening.benchmark import machine
from screening.engine import SAME_APPROACH_S
from screening.run import HORIZON_HOURS
from validation.socrates import (
    REPORT_KM,
    ReportFormatError,
    compare,
    parse_report,
    read_elements,
    saved_report,
)

OUTPUT = Path("reports/data/step_sizes.csv")
STEPS_S = (30.0, 60.0, 120.0)
WORKERS = 4
COLUMNS = (
    "step_s",
    "seconds",
    "workers",
    "worker_peak_mb",
    "pairs",
    "approaches",
    "lost",  # against the first step size
    "gained",
    "same_elements",
    "same_elements_found",
    "p95_miss_difference_km",
)


DIFFERENCE = """
SELECT a.primary_id, a.secondary_id, a.tca, a.miss_km, a.rel_speed_kms, min(b.miss_km)
FROM a LEFT JOIN b
    ON a.primary_id = b.primary_id
    AND a.secondary_id = b.secondary_id
    AND abs(date_diff('microsecond', a.tca, b.tca)) <= $same_s * 1e6
WHERE a.miss_km <= $report_km
GROUP BY ALL
HAVING min(b.miss_km) IS NULL OR min(b.miss_km) > $report_km
ORDER BY a.tca
"""


@dataclass(frozen=True)
class StepSize:
    numbers: dict[str, Any]
    lost: list[tuple[Any, ...]]  # reported with the first step size, not with this one
    gained: list[tuple[Any, ...]]


def difference(a: pa.Table, b: pa.Table) -> list[tuple[Any, ...]]:
    """Approaches reported in `a` and not in `b`; `other_miss_km` if `b` puts it beyond 5 km."""
    with duckdb.connect() as con:
        con.register("a", a)
        con.register("b", b)
        limits = {"same_s": SAME_APPROACH_S, "report_km": REPORT_KM}
        return con.execute(DIFFERENCE, limits).fetchall()


def step_sizes(  # noqa: PLR0913
    report: pa.Table,
    report_time: datetime,
    elements: pa.Table,
    satcat: pa.Table,
    *,
    steps: Sequence[float] = STEPS_S,
    hours: float = HORIZON_HOURS,
    workers: int = WORKERS,
) -> Iterator[StepSize]:
    reference: pa.Table | None = None
    for step_s in steps:
        result = compare(
            report, report_time, elements, satcat, hours=hours, step_s=step_s, workers=workers
        )
        if reference is None:
            reference = result.approaches
        lost = difference(reference, result.approaches)
        gained = difference(result.approaches, reference)
        numbers = result.summary | {"lost": len(lost), "gained": len(gained)}
        yield StepSize({name: numbers[name] for name in COLUMNS}, lost, gained)


def print_step_size(result: StepSize) -> None:
    row = result.numbers
    print(
        f"  {row['step_s']:4.0f} s steps  {row['seconds']:6.1f} s  "
        f"{row['worker_peak_mb']:6.0f} MB  {row['pairs']:14,d} pairs  "
        f"{row['approaches']:8,d} approaches  "
        f"found {row['same_elements_found']} of {row['same_elements']}",
        flush=True,
    )
    for name, rows in (("lost", result.lost), ("gained", result.gained)):
        for one, other, tca, miss, speed, elsewhere in rows[:5]:
            beyond = "not there" if elsewhere is None else f"{elsewhere:.6f} km"
            print(
                f"    {name}: {one} / {other} {tca.astimezone(UTC):%m-%d %H:%M:%S.%f} "
                f"{miss:.6f} km {speed:.6f} km/s, in the other: {beyond}",
                flush=True,
            )


def write_rows(rows: Sequence[dict[str, Any]], output: Path) -> None:
    with output.open("w", newline="") as file:
        writer = csv.DictWriter(file, COLUMNS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validation.step_size", description=__doc__)
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    commit_id = repo.branch(settings.default_branch).head.get_commit().id
    ref = repo.ref(commit_id)
    try:
        body, written = saved_report()
        report, elements = parse_report(body), read_elements(ref, written)
    except (AnalyticsError, ReportFormatError) as exc:
        print(f"NOT COMPARED: {exc}", file=sys.stderr)
        return 1
    satcat = from_parquet(get_object(ref, SILVER_SATCAT_PATH), SATCAT_SCHEMA)
    print(f"BM-4 on {machine()}")
    print(f"  SOCRATES report of {written:%Y-%m-%d %H:%M} UTC, {HORIZON_HOURS:.0f} h")
    print(f"  lakeFS commit {commit_id[:12]}")
    rows = []
    for result in step_sizes(report, written, elements, satcat, workers=args.workers):
        print_step_size(result)
        rows.append(result.numbers)
    write_rows(rows, OUTPUT)
    print(f"  written to {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
