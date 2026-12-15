"""The benchmarks compare like with like: every variant must give the same result."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from screening import benchmark
from screening.benchmark import BENCHMARKS, BenchmarkError, Row, pair_search, run, write_rows
from screening.engine import Settings
from tests.test_screening import START, crowded_shell, elements


def test_every_benchmark_runs_and_its_variants_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(benchmark, "HORIZON_HOURS", 3.0)
    monkeypatch.setattr(benchmark, "WORKERS", (1, 2))
    monkeypatch.setattr(benchmark, "TASK_HOURS", (1, 2))
    monkeypatch.setattr(benchmark, "CATALOG_SIZES", (50, 100, 5_000))
    monkeypatch.setattr("os.cpu_count", lambda: 2)

    rows = run(elements(*crowded_shell(150)), START, list(BENCHMARKS))

    assert [(r.benchmark, r.variant) for r in rows] == [
        ("BM-1", "all pairs"),
        ("BM-1", "shells"),
        ("BM-1", "shells and k-d tree"),
        ("BM-1", "k-d tree (used)"),
        ("BM-2", "1 worker"),
        ("BM-2", "2 workers"),
        ("BM-3", "1 h per task"),
        ("BM-3", "2 h per task"),
        ("BM-5", "50 objects"),
        ("BM-5", "100 objects"),
        ("BM-5", "150 objects"),
    ]
    assert rows[0].pairs == 150 * 149 // 2 * 361
    assert all(row.seconds > 0 for row in rows)
    assert all(50 < (row.worker_peak_mb or 0) < 5_000 for row in rows[4:8])


def test_missed_candidates_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    table = elements(*crowded_shell(150))
    # A report distance this large makes sure that there is something to miss in the first step.
    settings = Settings(START, hours=1, report_km=200.0)
    assert [row.missed for row in pair_search(table, settings)] == [0, 0, 0, 0]

    monkeypatch.setattr(benchmark, "SHELL_MARGIN_KM", -1e6)
    missed = [row.missed or 0 for row in pair_search(table, settings)]
    assert missed[1] == missed[2] > 0
    assert (missed[0], missed[3]) == (0, 0)


def test_pairs_missed_by_the_method_in_use_stop_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(benchmark, "tree_pairs", lambda *_: np.empty((0, 2), dtype=np.int64))

    with pytest.raises(BenchmarkError, match="misses"):
        list(pair_search(elements(*crowded_shell(150)), Settings(START, hours=1, report_km=200.0)))


def test_rows_are_written_as_csv(tmp_path: Path) -> None:
    write_rows([Row("BM-2", "1 worker", 195.98765, 7, 1.0)], tmp_path / "b.csv")

    assert (tmp_path / "b.csv").read_text() == (
        "benchmark,variant,seconds,pairs,speed_up,missed,worker_peak_mb\n"
        "BM-2,1 worker,195.988,7,1.000,,\n"
    )
