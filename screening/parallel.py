"""Runs the screening on all cores with Ray (FR-SCR3, ADR-0010).

The steps are cut into ranges and every range is one Ray task. The catalog is put into Ray's
object store once and shared by all tasks. A task whose worker dies is run again by Ray; because a
range always gives the same result, so does the whole run.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass

import pyarrow as pa
import ray

from screening.engine import Catalog, Counts, Screener, Settings, deduplicate

STEPS_PER_TASK = 240  # two hours of 30 s steps: a few seconds of work
TASK_RETRIES = 3


@dataclass(frozen=True)
class Screening:
    conjunctions: pa.Table
    counts: Counts
    objects: int
    workers: int
    seconds: float


def screen_range(catalog: Catalog, settings: Settings, steps: range) -> tuple[pa.Table, Counts]:
    return Screener(catalog, settings).screen(steps)


def split(steps: int, size: int = STEPS_PER_TASK) -> list[range]:
    return [range(first, min(first + size, steps)) for first in range(0, steps, size)]


def screen(elements: pa.Table, settings: Settings, workers: int | None = None) -> Screening:
    """Screen `elements` over the whole horizon on `workers` cores (default: all)."""
    workers = workers or os.cpu_count() or 1
    started = time.perf_counter()
    catalog = Catalog.from_table(elements)
    ranges = split(settings.steps)
    if workers == 1:
        results = [screen_range(catalog, settings, steps) for steps in ranges]
    else:
        results = _with_ray(catalog, settings, ranges, workers)
    return Screening(
        conjunctions=deduplicate(table for table, _ in results),
        counts=sum((counts for _, counts in results), Counts()),
        objects=len(catalog),
        workers=workers,
        seconds=time.perf_counter() - started,
    )


def _with_ray(
    catalog: Catalog, settings: Settings, ranges: list[range], workers: int
) -> list[tuple[pa.Table, Counts]]:
    ray.init(
        num_cpus=workers,
        include_dashboard=False,
        log_to_driver=False,
        logging_level=logging.WARNING,
    )
    try:
        shared = ray.put(catalog)
        task = ray.remote(num_cpus=1, max_retries=TASK_RETRIES)(screen_range)
        results: list[tuple[pa.Table, Counts]] = ray.get(
            [task.remote(shared, settings, steps) for steps in ranges]
        )
        return results
    finally:
        ray.shutdown()
