"""Compares our screening with CelesTrak's SOCRATES reports (VAL-1 to VAL-4).

SOCRATES lists the approaches within 5 km of every active satellite for seven days, computed with
other software (STK) from the same kind of public element sets. A fair comparison needs the *same*
element sets: an orbit that is a few hours newer can move an approach out of reach. The report
says how old the elements of each object were, which gives their epoch. So:

1. For every object, take the element set with that epoch from our lake. Where we do not have it,
   take the newest from before the report; such events are counted separately.
2. Screen the first 72 hours of the report with the normal engine.
3. Match events by pair and time (within 5 minutes), and look at both sides: what SOCRATES has and
   we do not (recall), and what we have and SOCRATES does not.

Written to main: `gold/validation/report={snapshot}/` (one row per event), `gold/validation_extra/…`
and `gold/validation_summary/…`.
"""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import duckdb
import lakefs
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv

from analytics.population import SNAPSHOT_WINDOW, AnalyticsError
from analytics.publish import publish_tables
from ingest.bronze import snapshot_id
from ingest.celestrak import DEFAULT_STATE_PATH, CelesTrakClient
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.landing import atomic_write
from ingest.omm import SCHEMA
from ingest.satcat import ACTIVE_STATUS_CODES, SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import SILVER_GP_PREFIX, from_parquet, partition_path
from ingest.sources import (
    Fetched,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from screening.engine import Settings
from screening.parallel import screen
from screening.publish import CO_ORBITING_KMS
from screening.run import HORIZON_HOURS, in_scope
from validate.physics import validate_physics

REPORTS = Path("data/socrates")
SQL_DIR = Path(__file__).with_name("sql")

REPORT_KM = 5.0
SEARCH_KM = 5.5  # to see events that we put just beyond the limit
TOLERANCE_S = 300.0  # VAL-2
EPOCH_TOLERANCE_S = 90.0  # the report gives the age in thousandths of a day, 86 s

_COLUMNS = {
    "NORAD_CAT_ID_1": ("norad_id_1", pa.int64()),
    "DSE_1": ("age_days_1", pa.float64()),
    "NORAD_CAT_ID_2": ("norad_id_2", pa.int64()),
    "DSE_2": ("age_days_2", pa.float64()),
    "TCA": ("tca", pa.string()),
    "TCA_RANGE": ("range_km", pa.float64()),
    "TCA_RELATIVE_SPEED": ("speed_kms", pa.float64()),
    "MAX_PROB": ("max_probability", pa.float64()),
}


class ReportFormatError(ValueError):
    """The report does not have the documented columns."""


# ---------------------------------------------------------------- report


def parse_report(body: bytes) -> pa.Table:
    """Events of a report, in time order and numbered."""
    try:
        raw = pa_csv.read_csv(
            io.BytesIO(body),
            convert_options=pa_csv.ConvertOptions(
                include_columns=list(_COLUMNS),
                column_types={theirs: kind for theirs, (_, kind) in _COLUMNS.items()},
            ),
        )
        # Written as 2026-12-20 23:42:31.751, in UTC.
        tca = np.array(raw.column("TCA").to_pylist(), dtype="datetime64[us]")
    except (KeyError, ValueError) as exc:  # includes ArrowInvalid
        raise ReportFormatError(f"SOCRATES report cannot be read: {exc}") from exc
    if raw.num_rows == 0:
        raise ReportFormatError("SOCRATES report is empty")
    table = raw.rename_columns([ours for ours, _ in _COLUMNS.values()])
    position = table.schema.get_field_index("tca")
    times = pa.array(tca.astype(np.int64), pa.int64()).cast(pa.timestamp("us", "UTC"))
    table = table.set_column(position, "tca", times)
    table = table.sort_by([("tca", "ascending"), ("norad_id_1", "ascending")])
    return table.add_column(0, "event", pa.array(range(table.num_rows), pa.int64()))


def report_epochs(events: pa.Table) -> dict[int, float]:
    """Epoch (seconds since 1970) of the element set that the report used, per object."""
    tca = events.column("tca").cast(pa.int64()).to_numpy() / 1e6
    ids = np.concatenate([events.column(f"norad_id_{n}").to_numpy() for n in (1, 2)])
    epochs = np.concatenate(
        [tca - events.column(f"age_days_{n}").to_numpy() * 86_400 for n in (1, 2)]
    )
    order = np.lexsort((epochs, ids))
    ids, epochs = ids[order], epochs[order]
    starts = np.flatnonzero(np.concatenate([[True], np.diff(ids) != 0]))
    return {
        int(ids[start]): float(np.median(epochs[start:end]))
        for start, end in zip(starts, [*starts[1:], len(ids)], strict=True)
    }


# ---------------------------------------------------------------- element sets


_ABOUT: list[pa.Field[Any]] = [
    pa.field("norad_id", pa.int64()),
    pa.field("reported", pa.bool_()),
    pa.field("same_elements", pa.bool_()),
]


def choose_elements(
    elements: pa.Table, epochs: dict[int, float], report_time: datetime
) -> tuple[pa.Table, pa.Table]:
    """(one element set per object, about the objects).

    The set with the epoch of the report if we have it, else the newest from before the report.
    """
    ordered = elements.sort_by([("norad_id", "ascending"), ("epoch", "ascending")])
    ids = ordered.column("norad_id").to_numpy()
    seconds = ordered.column("epoch").cast(pa.int64()).to_numpy() / 1e6
    starts = np.flatnonzero(np.concatenate([[True], np.diff(ids) != 0]))
    chosen: list[int] = []
    about: list[dict[str, Any]] = []
    for start, end in zip(starts, [*starts[1:], len(ids)], strict=True):
        norad_id = int(ids[start])
        wanted = epochs.get(norad_id)
        row = -1
        same = False
        if wanted is not None:
            row = int(start + np.argmin(np.abs(seconds[start:end] - wanted)))
            same = abs(seconds[row] - wanted) <= EPOCH_TOLERANCE_S
        if not same:
            before = np.searchsorted(seconds[start:end], report_time.timestamp(), side="right")
            if before == 0:
                continue
            row = int(start + before - 1)
        chosen.append(row)
        about.append({"norad_id": norad_id, "reported": wanted is not None, "same_elements": same})
    return ordered.take(pa.array(chosen, pa.int64())), pa.Table.from_pylist(
        about, pa.schema(_ABOUT)
    )


# ---------------------------------------------------------------- comparison


@dataclass(frozen=True)
class Comparison:
    events: pa.Table  # one row per SOCRATES event in the window
    extra: pa.Table  # ours that SOCRATES does not list
    approaches: pa.Table  # all of ours, to SEARCH_KM
    summary: dict[str, Any]


def compare(  # noqa: PLR0913
    report: pa.Table,
    report_time: datetime,
    elements: pa.Table,
    satcat: pa.Table,
    *,
    hours: float = HORIZON_HOURS,
    step_s: float = 30.0,
    workers: int | None = None,
) -> Comparison:
    """Screen the first `hours` of the report with its own element sets, and match."""
    first: datetime = report.column("tca")[0].as_py()
    start = first.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=hours)
    events = report.filter(pc.less(report.column("tca"), pa.scalar(end, report["tca"].type)))

    chosen, objects = choose_elements(elements, report_epochs(report), report_time)
    derived = validate_physics(chosen, report_time).valid
    scope = in_scope(derived, satcat)
    covered = pc.is_in(
        objects.column("norad_id"), value_set=derived.filter(scope).column("norad_id")
    )
    objects = objects.append_column("in_scope", covered)

    settings = Settings(start=start, hours=hours, step_s=step_s, report_km=SEARCH_KM)
    result = screen(derived.filter(scope), settings, workers)
    inside = pc.less(result.conjunctions.column("tca"), pa.scalar(end, report["tca"].type))
    conjunctions = result.conjunctions.filter(inside)

    with duckdb.connect() as con:
        for name, table in {
            "events": events,
            "objects": objects,
            "satcat": satcat,
            "conjunctions": conjunctions,
        }.items():
            con.register(name, table)
        limits = {"report_km": REPORT_KM, "tolerance_s": TOLERANCE_S}
        matched: pa.Table = con.sql(
            (SQL_DIR / "match.sql").read_text(), params=limits
        ).to_arrow_table()
        extra: pa.Table = con.sql(
            (SQL_DIR / "extra.sql").read_text(),
            params=limits
            | {"active_codes": sorted(ACTIVE_STATUS_CODES), "co_orbiting_kms": CO_ORBITING_KMS},
        ).to_arrow_table()
    summary = summarise(matched, extra) | {
        "start": start,
        "hours": hours,
        "step_s": step_s,
        "objects": result.objects,
        "workers": result.workers,
        "worker_peak_mb": result.worker_peak_mb,
        "pairs": result.counts.pairs,
        "approaches": conjunctions.filter(
            pc.less_equal(conjunctions.column("miss_km"), pa.scalar(REPORT_KM))
        ).num_rows,
        "seconds": result.seconds,
    }
    return Comparison(_utc(matched), _utc(extra), conjunctions, summary)


def _utc(table: pa.Table) -> pa.Table:
    """DuckDB returns times in the time zone of the computer."""
    utc = pa.timestamp("us", "UTC")
    fields = [f.with_type(utc) if pa.types.is_timestamp(f.type) else f for f in table.schema]
    return table.cast(pa.schema(fields))


def summarise(matched: pa.Table, extra: pa.Table) -> dict[str, Any]:
    """Recall and differences; the headline is for events with the same element sets."""

    outcome = np.array(matched.column("outcome").to_pylist(), dtype=object)
    # An event with an object that we do not know has no `same_elements`.
    same = np.array([bool(x) for x in matched.column("same_elements").to_pylist()], dtype=np.bool_)
    found, near, missed = (outcome == name for name in ("found", "found beyond 5 km", "missed"))
    compared = found | near | missed
    close = same & (found | near)
    miss = np.abs(matched.column("our_miss_km").to_numpy() - matched.column("range_km").to_numpy())[
        close
    ]
    tca = matched.column("tca_difference_s").to_numpy()[close]

    def count(mask: npt.NDArray[np.bool_]) -> int:
        return int(mask.sum())

    same_total, other_total = count(same & compared), count(~same & compared)
    same_found, other_found = count(same & found), count(~same & found)
    return {
        "events": matched.num_rows,
        "events_compared": same_total + other_total,
        "same_elements": same_total,
        "same_elements_found": same_found,
        "same_elements_beyond_limit": count(same & near),
        "recall_same_elements": same_found / same_total if same_total else None,
        "other_elements": other_total,
        "other_elements_found": other_found,
        "other_elements_beyond_limit": count(~same & near),
        "recall_other_elements": other_found / other_total if other_total else None,
        "median_tca_difference_s": float(np.median(tca)) if len(tca) else None,
        "p95_tca_difference_s": float(np.percentile(tca, 95)) if len(tca) else None,
        "median_miss_difference_km": float(np.median(miss)) if len(miss) else None,
        "p95_miss_difference_km": float(np.percentile(miss, 95)) if len(miss) else None,
        "extra": extra.num_rows,
        "extra_unexplained": extra.column("reason").to_pylist().count("unexplained"),
    }


# ---------------------------------------------------------------- run


def newest_report(client: CelesTrakClient, folder: Path = REPORTS) -> tuple[bytes, datetime]:
    """Download a report if a new one may exist; returns the newest and when it was written."""
    outcome = client.fetch_socrates()
    if isinstance(outcome, Fetched):
        written = (
            parsedate_to_datetime(outcome.last_modified).astimezone(UTC)
            if outcome.last_modified
            else outcome.fetched_at
        )
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write(folder / f"{snapshot_id(written)}.csv", outcome.body)
    return saved_report(folder)


def saved_report(folder: Path = REPORTS) -> tuple[bytes, datetime]:
    files = sorted(folder.glob("*.csv"))
    if not files:
        raise AnalyticsError("no SOCRATES report yet, run `make validate-socrates`")
    written = datetime.strptime(files[-1].stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return files[-1].read_bytes(), written


def read_elements(ref: lakefs.Reference, report_time: datetime) -> pa.Table:
    """All element sets in the lake with an epoch in the days before the report."""
    oldest = partition_path((report_time - SNAPSHOT_WINDOW).date())
    tables = [
        from_parquet(get_object(ref, item.path), SCHEMA)
        for item in ref.objects(prefix=f"{SILVER_GP_PREFIX}/")
        if item.path.endswith("/data.parquet") and item.path >= oldest
    ]
    if not tables:
        raise AnalyticsError("main has no catalog from the days before the report")
    return pa.concat_tables(tables)


def publish(
    repo: lakefs.Repository, commit_id: str, written: datetime, comparison: Comparison
) -> str:
    folder = f"report={snapshot_id(written)}"
    row = {"report": snapshot_id(written), "source_commit": commit_id} | comparison.summary
    return publish_tables(
        repo,
        commit_id,
        {
            f"gold/validation/{folder}/data.parquet": comparison.events,
            f"gold/validation_extra/{folder}/data.parquet": comparison.extra,
            f"gold/validation_summary/{folder}/data.parquet": pa.Table.from_pylist([row]),
        },
        f"SOCRATES report {snapshot_id(written)}",
    )


def print_comparison(written: datetime, comparison: Comparison) -> None:
    s = comparison.summary

    def share(found: int, total: int) -> str:
        return f"{found} of {total} ({found / total:.1%})" if total else "none"

    print(f"SOCRATES report of {written:%Y-%m-%d %H:%M} UTC")
    print(f"  {s['hours']:.0f} h from {s['start']:%Y-%m-%d %H:%M}, steps of {s['step_s']:.0f} s")
    print(f"  {s['objects']} objects screened in {s['seconds']:.0f} s on {s['workers']} workers")
    print(f"  {s['events']} events, {s['events_compared']} with objects that we screen")
    print("recall, what we found of the events that SOCRATES lists:")
    print(
        f"  same element sets    {share(s['same_elements_found'], s['same_elements'])}, "
        f"{s['same_elements_beyond_limit']} more found just beyond 5 km"
    )
    print(
        f"  other element sets   {share(s['other_elements_found'], s['other_elements'])}, "
        f"{s['other_elements_beyond_limit']} more found just beyond 5 km"
    )
    if s["median_tca_difference_s"] is not None:
        print("difference for the same element sets, median and 95%:")
        print(
            f"  time      {s['median_tca_difference_s'] * 1000:.1f} ms, "
            f"{s['p95_tca_difference_s'] * 1000:.1f} ms"
        )
        print(
            f"  distance  {s['median_miss_difference_km'] * 1000:.1f} m, "
            f"{s['p95_miss_difference_km'] * 1000:.1f} m"
        )
    with duckdb.connect() as con:
        con.register("events", comparison.events)
        con.register("extra", comparison.extra)
        rows = con.execute(
            "SELECT outcome, count(*) FROM events GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()
        print("all events: " + ", ".join(f"{name} {count}" for name, count in rows))
        rows = con.execute(
            "SELECT reason, count(*) FROM extra GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()
        print("ours that SOCRATES does not list: " + ", ".join(f"{n} {c}" for n, c in rows))
        for title, sql in (
            (
                "missed with the same element sets",
                "SELECT norad_id_1, norad_id_2, tca, range_km, speed_kms FROM events "
                "WHERE same_elements AND outcome = 'missed' ORDER BY range_km LIMIT 5",
            ),
            (
                "unexplained",
                "SELECT primary_id, secondary_id, tca, miss_km, rel_speed_kms FROM extra "
                "WHERE reason = 'unexplained' ORDER BY miss_km LIMIT 5",
            ),
        ):
            for one, other, tca, distance, speed in con.execute(sql).fetchall():
                print(
                    f"  {title}: {one} / {other} {tca.astimezone(UTC):%m-%d %H:%M:%S} "
                    f"{distance:.3f} km {speed:.3f} km/s"
                )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validation.socrates", description=__doc__)
    parser.add_argument("--workers", type=int, help="cores to use (default: all)")
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    commit_id = repo.branch(settings.default_branch).head.get_commit().id
    ref = repo.ref(commit_id)
    try:
        body, written = newest_report(CelesTrakClient(StateStore(DEFAULT_STATE_PATH)))
        comparison = compare(
            parse_report(body),
            written,
            read_elements(ref, written),
            from_parquet(get_object(ref, SILVER_SATCAT_PATH), SATCAT_SCHEMA),
            workers=args.workers,
        )
    except (SourceBlockedError, SourceRefusedError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except TransientError as exc:
        print(f"TRANSIENT: {exc}", file=sys.stderr)
        return 3
    except (AnalyticsError, ReportFormatError) as exc:
        print(f"NOT COMPARED: {exc}", file=sys.stderr)
        return 1
    print_comparison(written, comparison)
    print(f"merged into main as {publish(repo, commit_id, written, comparison)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
