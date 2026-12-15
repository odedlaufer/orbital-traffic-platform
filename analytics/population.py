"""Population analytics (FR-AN1): who and what is in orbit, from one merged commit.

Reads the latest catalog snapshot and SATCAT at a single lakeFS commit and writes:

- `silver/gp_derived/data.parquet`: the latest element set of every object in the snapshot, with
  derived orbit geometry, regime and flags (replaced on every run; lakeFS keeps the history);
- `gold/{table}/day=YYYY-MM-DD/data.parquet`: `catalog_summary`, `population_daily`,
  `population_by_launch_year`, `altitude_bands`, `constellations`;
- `gold/catalog_growth/data.parquet`: payloads and rocket bodies in orbit per year since 1957.

The tables are computed and checked first, then written on one `analytics-*` branch and merged,
so main never holds half an update. A snapshot that was already analysed with the same SQL is not
published again.
The SQL is in `analytics/sql/`.
"""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import lakefs
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ingest.bronze import (
    BRONZE_SATCAT_PREFIX,
    latest_bronze_path,
    latest_object,
    sha256_hex,
    snapshot_id,
)
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client, put_object
from ingest.omm import SCHEMA
from ingest.satcat import ACTIVE_STATUS_CODES, SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import PARQUET, SILVER_GP_PREFIX, from_parquet, partition_path, to_parquet
from ingest.spacetrack import GP_SUBJECT
from validate.checks import catalog_numbers
from validate.physics import validate_physics

SQL_DIR = Path(__file__).with_name("sql")
GP_DERIVED_PATH = "silver/gp_derived/data.parquet"
GROWTH = "catalog_growth"
SUMMARY = "catalog_summary"
DAILY_TABLES = (
    SUMMARY,
    "population_daily",
    "population_by_launch_year",
    "altitude_bands",
    "constellations",
)
SNAPSHOT_WINDOW = timedelta(days=11)  # the catalog query returns epochs of the last 10 days
MIN_COVERAGE = 0.9


class AnalyticsError(RuntimeError):
    """The inputs are missing or the results contradict them; nothing was written."""


@dataclass(frozen=True)
class Inputs:
    commit_id: str
    gp_snapshot: str
    satcat_snapshot: str
    elements: pa.Table  # latest valid element set per object, with derived columns
    satcat: pa.Table

    @property
    def taken_at(self) -> datetime:
        return _snapshot_time(self.gp_snapshot)

    @property
    def day(self) -> date:
        return self.taken_at.date()


@dataclass(frozen=True)
class PopulationRun:
    tables: dict[str, pa.Table]
    merge_commit: str | None  # None: this snapshot was analysed before


def model_version() -> str:
    """Identifies the SQL models, so that changed SQL is run again on the same snapshot."""
    models = sorted(SQL_DIR.glob("*.sql"))
    return sha256_hex(b"".join(path.read_bytes() for path in models))[:12]


def _snapshot_time(snapshot: str) -> datetime:
    return datetime.strptime(snapshot, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _snapshot_of(path: str) -> str:
    return Path(path).name.split(".")[0]


def table_path(table: str, day: date) -> str:
    return f"gold/{table}/{'' if table == GROWTH else f'day={day}/'}data.parquet"


# ---------------------------------------------------------------- inputs


def latest_elements(elements: pa.Table, object_ids: set[int]) -> pa.Table:
    """The newest element set of each listed object."""
    listed = elements.filter(
        pc.is_in(elements.column("norad_id"), value_set=pa.array(sorted(object_ids), pa.int64()))
    )
    ordered = listed.sort_by([("norad_id", "ascending"), ("epoch", "descending")])
    ids = ordered.column("norad_id").to_numpy()
    first = [index == 0 or ids[index] != ids[index - 1] for index in range(len(ids))]
    return ordered.filter(pa.array(first, pa.bool_()))


def read_inputs(ref: lakefs.Reference, commit_id: str) -> Inputs:
    """Latest catalog snapshot and SATCAT at `ref`."""
    gp_path = latest_bronze_path(ref, GP_SUBJECT)
    satcat_path = latest_object(ref, f"{BRONZE_SATCAT_PREFIX}/", ".csv")
    if gp_path is None or satcat_path is None:
        raise AnalyticsError("main needs a merged Space-Track catalog and a merged SATCAT first")

    snapshot = _snapshot_of(gp_path)
    taken_at = _snapshot_time(snapshot)
    oldest = partition_path((taken_at - SNAPSHOT_WINDOW).date())
    paths = [
        item.path
        for item in ref.objects(prefix=f"{SILVER_GP_PREFIX}/")
        if item.path.endswith("/data.parquet") and item.path >= oldest
    ]
    silver = pa.concat_tables(
        [SCHEMA.empty_table(), *(from_parquet(get_object(ref, p), SCHEMA) for p in paths)]
    )
    latest = latest_elements(silver, catalog_numbers(get_object(ref, gp_path)))
    return Inputs(
        commit_id=commit_id,
        gp_snapshot=snapshot,
        satcat_snapshot=_snapshot_of(satcat_path),
        elements=validate_physics(latest, taken_at).valid,
        satcat=from_parquet(get_object(ref, SILVER_SATCAT_PATH), SATCAT_SCHEMA),
    )


# ---------------------------------------------------------------- compute


def compute(inputs: Inputs) -> dict[str, pa.Table]:
    """Run the SQL models; returns the gold tables by name."""
    params: dict[str, Any] = {
        "active_codes": sorted(ACTIVE_STATUS_CODES),
        "day": inputs.day,
        "gp_snapshot": inputs.gp_snapshot,
        "satcat_snapshot": inputs.satcat_snapshot,
        "source_commit": inputs.commit_id,
        "model_version": model_version(),
    }
    with duckdb.connect() as con:

        def run(model: str) -> pa.Table:
            sql = (SQL_DIR / f"{model}.sql").read_text()
            used = {name: value for name, value in params.items() if f"${name}" in sql}
            table: pa.Table = con.sql(sql, params=used).to_arrow_table()
            return table

        con.register("elements", inputs.elements)
        con.register("satcat", inputs.satcat)
        con.register("constellation_names", run("constellation_names"))
        con.register("objects", run("objects"))
        return {model: run(model) for model in (*DAILY_TABLES, GROWTH)}


def check(tables: dict[str, pa.Table]) -> None:
    """Refuse results that do not add up or cover too little of the catalog."""
    [summary] = tables[SUMMARY].to_pylist()
    objects = summary["objects"]
    problems = [
        f"{name} adds up to {total}, not {expected}"
        for name, total, expected in (
            ("population_daily", _total(tables["population_daily"], "objects"), objects),
            ("constellations", _total(tables["constellations"], "payloads"), summary["payloads"]),
        )
        if total != expected
    ]
    if objects < MIN_COVERAGE * summary["satcat_in_orbit"]:
        problems.append(
            f"only {objects} of {summary['satcat_in_orbit']} objects that SATCAT has in orbit"
        )
    if problems:
        raise AnalyticsError("; ".join(problems))


def _total(table: pa.Table, column: str) -> int:
    return sum(int(value or 0) for value in table.column(column).to_pylist())


# ---------------------------------------------------------------- publish


def already_analysed(ref: lakefs.Reference, inputs: Inputs) -> bool:
    path = table_path(SUMMARY, inputs.day)
    if not ref.object(path).exists():
        return False
    [summary] = pq.read_table(io.BytesIO(get_object(ref, path)), partitioning=None).to_pylist()
    analysed = (summary["gp_snapshot"], summary["satcat_snapshot"], summary.get("model_version"))
    return analysed == (inputs.gp_snapshot, inputs.satcat_snapshot, model_version())


def analyse_population(
    repo: lakefs.Repository, *, now: datetime | None = None, default_branch: str = "main"
) -> PopulationRun:
    """Compute the population tables for the newest snapshot and merge them into main."""
    main = repo.branch(default_branch)
    commit_id = main.head.get_commit().id
    ref = repo.ref(commit_id)
    inputs = read_inputs(ref, commit_id)
    tables = compute(inputs)
    check(tables)
    if already_analysed(ref, inputs):
        return PopulationRun(tables, None)

    run_id = f"analytics-{snapshot_id(now or datetime.now(UTC))}"
    branch = repo.branch(run_id).create(source_reference=commit_id)
    put_object(branch, GP_DERIVED_PATH, to_parquet(inputs.elements), PARQUET)
    for name, table in tables.items():
        put_object(branch, table_path(name, inputs.day), to_parquet(table), PARQUET)
    metadata = {
        "run_id": run_id,
        "source_commit": commit_id,
        "gp_snapshot": inputs.gp_snapshot,
        "satcat_snapshot": inputs.satcat_snapshot,
    }
    branch.commit(message=f"analytics(population): {inputs.day}", metadata=metadata)
    merge_commit = branch.merge_into(
        main, message=f"publish({run_id}): population {inputs.day}", metadata=metadata
    )
    branch.delete()
    return PopulationRun(tables, merge_commit)


# ---------------------------------------------------------------- command line


def print_run(run: PopulationRun) -> None:
    [s] = run.tables[SUMMARY].to_pylist()
    print(f"population {s['day']} (catalog {s['gp_snapshot']}, SATCAT {s['satcat_snapshot']})")
    print(
        f"  {s['objects']} objects ({s['satcat_in_orbit']} in orbit according to SATCAT), "
        f"{s['six_digit_objects']} with 6-digit numbers, {s['leo_objects']} in LEO"
    )
    print(
        f"  {s['payloads']} payloads ({s['active_payloads']} active), {s['rocket_bodies']} rocket "
        f"bodies, {s['debris']} debris, {s['unknown']} unknown"
    )
    for title, sql in (
        ("regime", "SELECT regime, sum(objects) FROM t GROUP BY ALL ORDER BY 2 DESC"),
        ("owner", "SELECT owner, sum(objects) FROM t GROUP BY ALL ORDER BY 2 DESC LIMIT 8"),
    ):
        with duckdb.connect() as con:
            con.register("t", run.tables["population_daily"])
            rows = con.execute(sql).fetchall()
        print(f"  by {title}: " + ", ".join(f"{name} {count}" for name, count in rows))
    for row in run.tables["constellations"].to_pylist():
        print(
            f"  {row['constellation']:15s} {row['payloads']:6d} payloads, "
            f"{row['active_payloads']:6d} active ({row['share_of_active']:.1%})"
        )
    for row in run.tables[GROWTH].to_pylist()[-6:]:
        print(
            f"  {row['year']} {row['object_type']}: {row['in_orbit']} in orbit, "
            f"{row['launched']} launched, {row['decayed']} decayed"
        )
    if run.merge_commit is None:
        print("  nothing new: this snapshot was analysed before")
    else:
        print(f"  merged into main as {run.merge_commit}")


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m analytics.population", description=__doc__).parse_args(
        argv
    )
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    try:
        run = analyse_population(repo)
    except AnalyticsError as exc:
        print(f"NOT PUBLISHED: {exc}", file=sys.stderr)
        return 1
    print_run(run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
