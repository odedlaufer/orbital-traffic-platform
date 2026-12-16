"""Export the newest gold tables as CSV files for the static reports (ADR-0008).

The files in `reports/data/` are committed, so the reports build from a fresh clone without the
lake. They hold counts only: no element sets and no per-object rows (ADR-0005).
"""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Sequence
from pathlib import Path

import lakefs
import pyarrow as pa
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq

from analytics.population import DAILY_TABLES, GROWTH
from ingest.bronze import latest_object
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client

REPORT_DATA = Path("reports/data")
STORM_TABLES = ("storms", "storm_impact", "storm_response")  # from `make storm-impact`


def read_newest(ref: lakefs.Reference, table: str) -> pa.Table:
    """The newest version of a gold table at `ref` (paths of daily tables sort by day)."""
    path = latest_object(ref, f"gold/{table}/", ".parquet")
    if path is None:
        raise LookupError(f"gold/{table} is empty; run `make population` first")
    return pq.read_table(io.BytesIO(get_object(ref, path)), partitioning=None)


def export(ref: lakefs.Reference, folder: Path = REPORT_DATA) -> list[Path]:
    """Write one CSV per table; nothing is written unless the population tables can be read.

    The storm tables need the two-year history. Without them the committed files stay as they are.
    """
    tables = {name: read_newest(ref, name) for name in (*DAILY_TABLES, GROWTH)}
    for name in STORM_TABLES:
        if ref.object(f"gold/{name}/data.parquet").exists():
            tables[name] = read_newest(ref, name)
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for name, table in tables.items():
        path = folder / f"{name}.csv"
        pa_csv.write_csv(table, path)
        paths.append(path)
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m analytics.export", description=__doc__).parse_args(argv)
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    try:
        paths = export(repo.branch(settings.default_branch))
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 1
    for path in paths:
        print(f"  wrote {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
