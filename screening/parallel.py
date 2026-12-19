"""Runs the screening on all cores with Ray (FR-SCR3, ADR-0010).

The steps are cut into ranges and every range is one Ray task. The catalog is put into Ray's
object store once and shared by all tasks. A task whose worker dies is run again by Ray; because a
range always gives the same result, so does the whole run.

A task whose worker Ray's memory monitor kills is not run again: Ray would repeat it forever,
whatever `max_retries` says, and the run would never end. The run fails instead, within seconds.
"""

from __future__ import annotations

import logging
import os
import resource
import sys
import time
from dataclasses import dataclass

import pyarrow as pa
import ray

from screening.engine import Catalog, Counts, Screener, Settings, deduplicate

TASK_HOURS = 2.0  # a few seconds of work
TASK_RETRIES = 3  # a worker that dies, e.g. killed from outside
# Ray retries a task its memory monitor killed without limit (docs: OOM prevention); 0: no retry.
OOM_RETRIES = "0"


@dataclass(frozen=True)
class Screening:
    conjunctions: pa.Table
    counts: Counts
    objects: int
    workers: int
    seconds: float
    worker_peak_mb: float = 0.0  # the largest worker; 1 worker: this process


@dataclass(frozen=True)
class RangeResult:
    conjunctions: pa.Table
    counts: Counts
    peak_mb: float


def screen_range(catalog: Catalog, settings: Settings, steps: range) -> RangeResult:
    conjunctions, counts = Screener(catalog, settings).screen(steps)
    return RangeResult(conjunctions, counts, _peak_mb())


def _peak_mb() -> float:
    """Most memory this process has used; macOS reports bytes, Linux kilobytes."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1e6 if sys.platform == "darwin" else 1e3)


def split(steps: int, size: int) -> list[range]:
    return [range(first, min(first + size, steps)) for first in range(0, steps, size)]


def screen(
    elements: pa.Table,
    settings: Settings,
    workers: int | None = None,
    task_hours: float = TASK_HOURS,
) -> Screening:
    """Screen `elements` over the whole horizon on `workers` cores (default: all)."""
    workers = workers or os.cpu_count() or 1
    started = time.perf_counter()
    catalog = Catalog.from_table(elements)
    ranges = split(settings.steps, round(task_hours * 3600 / settings.step_s))
    if workers == 1:
        results = [screen_range(catalog, settings, steps) for steps in ranges]
    else:
        results = _with_ray(catalog, settings, ranges, workers)
    return Screening(
        conjunctions=deduplicate(r.conjunctions for r in results),
        counts=sum((r.counts for r in results), Counts()),
        objects=len(catalog),
        workers=workers,
        seconds=time.perf_counter() - started,
        worker_peak_mb=max((r.peak_mb for r in results), default=0.0),
    )


def _with_ray(
    catalog: Catalog, settings: Settings, ranges: list[range], workers: int
) -> list[RangeResult]:
    os.environ.setdefault("RAY_task_oom_retries", OOM_RETRIES)  # read when Ray starts
    ray.init(
        num_cpus=workers,
        include_dashboard=False,
        log_to_driver=False,
        logging_level=logging.WARNING,
    )
    try:
        shared = ray.put(catalog)
        task = ray.remote(num_cpus=1, max_retries=TASK_RETRIES)(screen_range)
        results: list[RangeResult] = ray.get(
            [task.remote(shared, settings, steps) for steps in ranges]
        )
        return results
    finally:
        ray.shutdown()
