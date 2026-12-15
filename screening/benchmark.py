"""Benchmarks of the screening on the newest merged catalog (BM-1, BM-2, BM-3, BM-5).

- **BM-1** How to find candidate pairs: compare all pairs, only pairs in overlapping shells, the
  k-d tree, or both. Measured on 2 or 60 steps on one core, and scaled to the 72 hours. All four
  apply the same straight-line filter, so they should leave the same candidates; the ones that a
  variant misses are counted in the steps that were also done with all pairs.
- **BM-2** Number of workers, for the full 72 hours.
- **BM-3** Hours per Ray task, for the full 72 hours on all cores.
- **BM-5** Size of the catalog: random samples, 12 hours on one core.

Nothing is published. The numbers are printed and written to `reports/data/benchmarks.csv`.
BM-4 (step size against recall) needs the SOCRATES reports and follows with them.
"""

from __future__ import annotations

import argparse
import csv
import os
import platform
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from analytics.population import AnalyticsError, read_inputs
from ingest.lake import LakeSettings, ensure_repository, make_client
from screening.engine import (
    SECONDS_PER_DAY,
    Catalog,
    Floats,
    Ints,
    Screener,
    Settings,
    straight_line,
    tree_pairs,
)
from screening.parallel import Screening, screen
from screening.run import HORIZON_HOURS, select_objects

OUTPUT = Path("reports/data/benchmarks.csv")
COLUMNS = ("benchmark", "variant", "seconds", "pairs", "speed_up", "missed", "worker_peak_mb")

SHELL_MARGIN_KM = 30.0  # SGP4 positions leave the mean perigee-apogee range by 10 to 20 km
SAMPLED_STEPS = 60
SAMPLED_STEPS_ALL_PAIRS = 2
ROWS_PER_BLOCK = 200  # objects compared with all others at once
WORKERS = (1, 2, 4, 8)
TASK_HOURS = (1, 2, 6, 24)
CATALOG_SIZES = (5_000, 10_000, 20_000)
SCALING_HOURS = 12.0
SEED = 20_261_215


@dataclass(frozen=True)
class Row:
    benchmark: str
    variant: str
    seconds: float
    pairs: int
    speed_up: float | None = None
    missed: int | None = None  # BM-1: candidates that comparing all pairs finds and this does not
    worker_peak_mb: float | None = None


class BenchmarkError(RuntimeError):
    """Two variants that must agree gave different results."""


# ---------------------------------------------------------------- BM-1


@dataclass(frozen=True)
class Step:
    """All objects at one moment."""

    position: Floats
    velocity: Floats
    perigee_km: Floats
    apogee_km: Floats
    half_step: float
    limit: float


type Found = tuple[set[tuple[int, int]], int]  # candidates, pairs compared
type Search = Callable[[Step], Found]


def _shells_overlap(step: Step, first: Ints, second: Ints) -> npt.NDArray[np.bool_]:
    overlap: npt.NDArray[np.bool_] = (
        step.perigee_km[first] <= step.apogee_km[second] + SHELL_MARGIN_KM
    ) & (step.perigee_km[second] <= step.apogee_km[first] + SHELL_MARGIN_KM)
    return overlap


def _compare(step: Step, first: Ints, second: Ints) -> set[tuple[int, int]]:
    close, _ = straight_line(
        step.position[second] - step.position[first],
        step.velocity[second] - step.velocity[first],
        step.half_step,
        step.limit,
    )
    return set(zip(first[close].tolist(), second[close].tolist(), strict=True))


def _blocks(objects: int) -> Iterator[tuple[Ints, Ints]]:
    """Every pair once, in blocks that fit in memory."""
    for start in range(0, objects, ROWS_PER_BLOCK):
        rows = np.arange(start, min(start + ROWS_PER_BLOCK, objects))
        first, second = np.meshgrid(rows, np.arange(start, objects), indexing="ij")
        upper = second > first
        yield first[upper], second[upper]


def all_pairs(step: Step) -> Found:
    found: set[tuple[int, int]] = set()
    compared = 0
    for first, second in _blocks(len(step.position)):
        found |= _compare(step, first, second)
        compared += len(first)
    return found, compared


def shells(step: Step) -> Found:
    found: set[tuple[int, int]] = set()
    compared = 0
    for first, second in _blocks(len(step.position)):
        overlap = _shells_overlap(step, first, second)
        found |= _compare(step, first[overlap], second[overlap])
        compared += int(overlap.sum())
    return found, compared


def tree(step: Step) -> Found:
    pairs = tree_pairs(step.position, step.velocity, step.half_step, step.limit)
    pairs = np.sort(pairs, axis=1)
    return _compare(step, pairs[:, 0], pairs[:, 1]), len(pairs)


def shells_and_tree(step: Step) -> Found:
    pairs = tree_pairs(step.position, step.velocity, step.half_step, step.limit)
    pairs = np.sort(pairs, axis=1)
    pairs = pairs[_shells_overlap(step, pairs[:, 0], pairs[:, 1])]
    return _compare(step, pairs[:, 0], pairs[:, 1]), len(pairs)


SEARCHES: dict[str, tuple[Search, int]] = {
    "all pairs": (all_pairs, SAMPLED_STEPS_ALL_PAIRS),
    "shells": (shells, SAMPLED_STEPS_ALL_PAIRS),
    "shells and k-d tree": (shells_and_tree, SAMPLED_STEPS),
    "k-d tree (used)": (tree, SAMPLED_STEPS),
}


def sample_steps(elements: pa.Table, settings: Settings, count: int) -> list[Step]:
    """`count` steps spread evenly over the window."""
    screener = Screener(Catalog.from_table(elements), settings)
    times = np.linspace(0, settings.steps - 1, count).astype(np.int64) * settings.step_s
    errors, positions, velocities = screener.array.sgp4(
        np.full(count, screener.start_jd), screener.start_fraction + times / SECONDS_PER_DAY
    )
    perigee = elements.column("perigee_km").to_numpy()
    apogee = elements.column("apogee_km").to_numpy()
    steps = []
    for index in range(count):
        alive = errors[:, index] == 0
        steps.append(
            Step(
                position=np.ascontiguousarray(positions[alive, index]),
                velocity=np.ascontiguousarray(velocities[alive, index]),
                perigee_km=perigee[alive],
                apogee_km=apogee[alive],
                half_step=settings.step_s / 2.0,
                limit=settings.report_km + settings.margin_km,
            )
        )
    return steps


def pair_search(elements: pa.Table, settings: Settings) -> Iterator[Row]:
    steps = sample_steps(elements, settings, SAMPLED_STEPS)
    expected: list[set[tuple[int, int]]] = []
    slowest = 0.0
    for name, (search, count) in SEARCHES.items():
        started = time.perf_counter()
        results = [search(step) for step in steps[:count]]
        seconds = (time.perf_counter() - started) / count * settings.steps
        found = [candidates for candidates, _ in results]
        expected = expected or found
        missed = sum(len(all_ - mine) for mine, all_ in zip(found, expected, strict=False))
        if missed and search is tree:
            raise BenchmarkError(f"{name}: misses {missed} candidates that all pairs finds")
        slowest = slowest or seconds
        pairs = round(sum(compared for _, compared in results) / count * settings.steps)
        yield Row("BM-1", name, seconds, pairs, slowest / seconds, missed)


# ---------------------------------------------------------------- BM-2, BM-3, BM-5


def _same(result: Screening, reference: Screening, variant: str) -> None:
    if not result.conjunctions.equals(reference.conjunctions):
        raise BenchmarkError(f"{variant}: other conjunctions than the first run")


def worker_counts(elements: pa.Table, settings: Settings) -> Iterator[Row]:
    cores = os.cpu_count() or 1
    reference: Screening | None = None
    for workers in sorted({*(n for n in WORKERS if n <= cores), cores}):
        result = screen(elements, settings, workers)
        reference = reference or result
        _same(result, reference, f"{workers} workers")
        yield Row(
            "BM-2",
            f"{workers} worker{'s' if workers > 1 else ''}",
            result.seconds,
            result.counts.pairs,
            reference.seconds / result.seconds,
            worker_peak_mb=result.worker_peak_mb,
        )


def task_sizes(elements: pa.Table, settings: Settings) -> Iterator[Row]:
    reference: Screening | None = None
    for hours in TASK_HOURS:
        steps = round(hours * 3600 / settings.step_s)
        result = screen(elements, settings, steps_per_task=steps)
        reference = reference or result
        _same(result, reference, f"{hours} h per task")
        yield Row(
            "BM-3",
            f"{hours} h per task",
            result.seconds,
            result.counts.pairs,
            worker_peak_mb=result.worker_peak_mb,
        )


def catalog_sizes(elements: pa.Table, settings: Settings) -> Iterator[Row]:
    window = Settings(settings.start, hours=min(SCALING_HOURS, settings.hours))
    order = np.random.default_rng(SEED).permutation(elements.num_rows)
    for size in (*(n for n in CATALOG_SIZES if n < elements.num_rows), elements.num_rows):
        result = screen(elements.take(np.sort(order[:size])), window, workers=1)
        yield Row("BM-5", f"{size} objects", result.seconds, result.counts.pairs)


BENCHMARKS: dict[str, Callable[[pa.Table, Settings], Iterator[Row]]] = {
    "BM-1": pair_search,
    "BM-2": worker_counts,
    "BM-3": task_sizes,
    "BM-5": catalog_sizes,
}


# ---------------------------------------------------------------- command line


def machine() -> str:
    name = platform.machine()
    if sys.platform == "darwin":
        command = ["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"]
        name = subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    return f"{name}, {os.cpu_count()} cores, Python {platform.python_version()}"


def print_row(row: Row) -> None:
    speed_up = f"{row.speed_up:8.1f} x" if row.speed_up is not None else " " * 10
    memory = f"{row.worker_peak_mb:8.0f} MB" if row.worker_peak_mb is not None else ""
    missed = f"  misses {row.missed}" if row.missed else ""
    print(
        f"  {row.benchmark}  {row.variant:20s} {row.seconds:10.1f} s {speed_up} "
        f"{row.pairs:18,d} pairs {memory}{missed}".rstrip(),
        flush=True,
    )


def write_rows(rows: Sequence[Row], output: Path) -> None:
    with output.open("w", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(COLUMNS)
        for row in rows:
            values = [getattr(row, column) for column in COLUMNS]
            writer.writerow([f"{v:.3f}" if isinstance(v, float) else v for v in values])


def run(elements: pa.Table, start: datetime, names: Sequence[str]) -> list[Row]:
    settings = Settings(start, hours=HORIZON_HOURS)
    rows = []
    for name in names:
        for row in BENCHMARKS[name](elements, settings):
            print_row(row)
            rows.append(row)
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m screening.benchmark", description=__doc__)
    parser.add_argument("--only", choices=sorted(BENCHMARKS), help="one benchmark; not written")
    args = parser.parse_args(argv)

    lake = LakeSettings()
    repo = ensure_repository(make_client(lake), lake)
    commit_id = repo.branch(lake.default_branch).head.get_commit().id
    try:
        inputs = read_inputs(repo.ref(commit_id), commit_id)
    except AnalyticsError as exc:
        print(exc, file=sys.stderr)
        return 1
    elements = select_objects(inputs)
    print(f"benchmarks on {machine()}")
    print(f"  catalog {inputs.gp_snapshot}, {elements.num_rows} objects, 72 h in 30 s steps")
    rows = run(elements, inputs.taken_at, [args.only] if args.only else list(BENCHMARKS))
    if not args.only:
        write_rows(rows, OUTPUT)
        print(f"  written to {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
