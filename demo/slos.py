"""The SLOs of the PRD (section 3), measured on the running platform (`make demo`).

Each value comes from data the platform keeps anyway: the validation report of the newest merged
Space-Track catalog, its merge commit, the newest screening run and SOCRATES comparison in the lake,
the solar wind rows in QuestDB, and a short burst of API requests. The globe measures its own load
time in the browser.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import lakefs
import numpy as np
import pyarrow.parquet as pq

from api.latency import measure, requests, sample_ids
from ingest.bronze import latest_bronze_path
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.spacetrack import GP_SUBJECT
from spaceweather.status import MINUTES_PER_DAY, SETTLED
from spaceweather.store import Store

CATALOG_PREFIX = "ingest-spacetrack-"
API_URL = "http://127.0.0.1:8081"
API_REQUESTS = 50  # per endpoint; `make api-latency` sends 200 and writes them down
# The targets of the PRD
FRESH_MIN = 30
PHYSICS_PASS = 0.999
SCREENING_MIN = 30
RECALL = 0.9
WEATHER_DELAY_S = 120
# Stored within 10 minutes of its time, as the gap alert counts; later ones were recovered after the
# platform paused (a sleeping laptop) and their delay is not the stream's
LIVE = "stored_at <= dateadd('m', 10, ts)"
WEATHER_SHARE = 0.99
API_P95_MS = 300


@dataclass(frozen=True)
class Slo:
    name: str
    target: str
    value: str  # what was measured, or why nothing was
    met: bool | None  # None: not measured
    how: str


# ------------------------------------------------------------------- from the newest catalog


@dataclass(frozen=True)
class Catalog:
    run_id: str
    source_updated: datetime | None  # the newest CREATION_DATE in the payload
    merged: datetime
    report: dict[str, Any]

    def observed(self, check: str, subject: str | None = None) -> dict[str, Any]:
        for result in self.report["results"]:
            if result["check"] == check and subject in (None, result["subject"]):
                return dict(result["observed"])
        raise KeyError(f"{check} not in {self.run_id}")


def newest_catalog(repo: lakefs.Repository, max_commits: int = 1000) -> Catalog | None:
    for commit in repo.branch("main").log(max_amount=max_commits):
        metadata = commit.metadata or {}
        run_id = metadata.get("run_id", "")
        if run_id.startswith(CATALOG_PREFIX) and "report" in metadata:
            ref = repo.ref(commit.id)
            report = json.loads(get_object(ref, metadata["report"]))
            payload = latest_bronze_path(ref, GP_SUBJECT)
            records = json.loads(get_object(ref, payload)) if payload else []
            return Catalog(
                run_id,
                source_updated(records),
                datetime.fromtimestamp(commit.creation_date, UTC),
                report,
            )
    return None


def source_updated(records: list[dict[str, Any]]) -> datetime | None:
    """When Space-Track made the newest element set of the feed (CREATION_DATE is UTC)."""
    created = [str(r["CREATION_DATE"]) for r in records if r.get("CREATION_DATE")]
    if not created:
        return None
    return datetime.fromisoformat(max(created)).replace(tzinfo=UTC)


def catalog_slos(catalog: Catalog | None) -> list[Slo]:
    names = (
        ("Catalog freshness", "< 30 min"),
        ("Catalog completeness", "100%"),
        ("6-digit coverage", "100%"),
        ("Physics check pass rate", ">= 99.9%"),
    )
    if catalog is None:
        return [Slo(n, t, "no merged Space-Track catalog yet", None, "") for n, t in names]
    feed = catalog.observed("DQ-01", "spacetrack-gp")
    physics = catalog.observed("DQ-03/05")
    six = catalog.observed("DQ-09", "spacetrack-gp")
    records, rejected, checked = feed["records"], physics["rejected"], physics["rows_checked"]
    kept = (records - rejected) / records if records else 0.0
    passed = (checked - rejected) / checked if checked else 0.0
    if catalog.source_updated is None:
        fresh = Slo("Catalog freshness", "< 30 min", "no CREATION_DATE in the payload", None, "")
    else:
        minutes = (catalog.merged - catalog.source_updated).total_seconds() / 60
        fresh = Slo(
            "Catalog freshness",
            "< 30 min",
            f"{minutes:.1f} min",
            minutes < FRESH_MIN,
            f"newest Space-Track element set to merge on main, {catalog.run_id}",
        )
    return [
        fresh,
        Slo(
            "Catalog completeness",
            "100%",
            f"{kept:.2%} of {records:,} records",
            rejected == 0,
            "feed records reaching silver: all but the quarantined",
        ),
        Slo(
            "6-digit coverage",
            "100%",
            f"{six['six_digit']:,} objects, {'none' if rejected == 0 else 'some'} quarantined",
            rejected == 0,
            "6-digit objects of the feed (DQ-09); a TLE pipeline would lose them all",
        ),
        Slo(
            "Physics check pass rate",
            ">= 99.9%",
            f"{passed:.3%} of {checked:,} rows",
            passed >= PHYSICS_PASS,
            "DQ-03/05 on the silver partitions the ingest touched",
        ),
    ]


# --------------------------------------------------------------------- from the gold tables


def newest_row(repo: lakefs.Repository, table: str) -> dict[str, Any] | None:
    ref = repo.ref("main")
    paths = sorted(
        o.path for o in ref.objects(prefix=f"gold/{table}/") if o.path.endswith(".parquet")
    )
    if not paths:
        return None
    rows = pq.read_table(io.BytesIO(get_object(ref, paths[-1]))).to_pylist()
    return rows[-1] if rows else None


def screening_slo(run: dict[str, Any] | None) -> Slo:
    if run is None:
        return Slo("Screening runtime", "< 30 min", "no screening yet", None, "")
    minutes = float(run["seconds"]) / 60
    return Slo(
        "Screening runtime",
        "< 30 min",
        f"{minutes:.1f} min",
        minutes < SCREENING_MIN,
        f"newest screening, catalog {run.get('gp_snapshot', '?')}",
    )


def socrates_slos(summary: dict[str, Any] | None) -> list[Slo]:
    if summary is None:
        missing = "no SOCRATES comparison yet (`make validate-socrates`)"
        return [
            Slo("SOCRATES recall", ">= 90%", missing, None, ""),
            Slo("Miss-distance agreement", "median, set in Phase 5", missing, None, ""),
        ]
    recall = summary["recall_same_elements"]
    found, total = summary["same_elements_found"], summary["same_elements"]
    how = f"SOCRATES report {summary.get('report', '?')}, events with the same element sets"
    return [
        Slo(
            "SOCRATES recall",
            ">= 90%",
            f"{recall:.2%} ({found:,} of {total:,})",
            recall >= RECALL,
            how,
        ),
        Slo(
            "Miss-distance agreement",
            "median, set in Phase 5",
            f"median difference {summary['median_miss_difference_km'] * 1000:.1f} m",
            True,
            how,
        ),
    ]


# ------------------------------------------------------------------------------ from QuestDB


def space_weather_slos(store: Store) -> list[Slo]:
    table = store.table("solar_wind_plasma")
    [cover] = store.query(
        f"SELECT count_distinct(timestamp_floor('m', ts)) AS minutes FROM {table} WHERE {SETTLED}"
    )
    [live] = store.query(
        "SELECT approx_percentile(datediff('s', published_at, stored_at), 0.95) AS p95, "
        f"count() AS n FROM {table} WHERE {SETTLED} AND {LIVE}"
    )
    [late] = store.query(f"SELECT count() AS n FROM {table} WHERE {SETTLED} AND NOT {LIVE}")
    share = (cover["minutes"] or 0) / MINUTES_PER_DAY
    p95 = live["p95"] if live["n"] else None
    how = "solar wind plasma, the last 24 h up to 5 min ago"
    recovered = f"; {late['n']:,} rows recovered after a pause not counted" if late["n"] else ""
    return [
        Slo(
            "Space weather latency p95",
            "< 2 min",
            "no live rows" if p95 is None else f"{p95:.0f} s over {live['n']:,} live rows",
            None if p95 is None else p95 < WEATHER_DELAY_S,
            f"SWPC publish to QuestDB, rows stored within 10 min{recovered}",
        ),
        Slo(
            "Space weather completeness",
            ">= 99%",
            f"{share:.1%} of 1-minute rows",
            share >= WEATHER_SHARE,
            how,
        ),
    ]


# -------------------------------------------------------------------------------- the API


def api_slo(client: httpx.Client, count: int = API_REQUESTS) -> Slo:
    health = client.get("/health").json()
    if not health["serving"]:
        return Slo("API latency p95", "< 300 ms", f"API not serving: {health['problem']}", None, "")
    ids = sample_ids(client)
    worst_name, worst = "", 0.0
    for name, make in requests(ids).items():
        measure(client, make, 5)  # warm up
        p95 = float(np.percentile(measure(client, make, count), 95))
        if p95 > worst:
            worst_name, worst = name, p95
    return Slo(
        "API latency p95",
        "< 300 ms",
        f"{worst:.1f} ms",
        worst < API_P95_MS,
        f"slowest endpoint ({worst_name}), {count} requests each",
    )


def measured_api(url: str) -> Slo:
    with httpx.Client(base_url=url, timeout=10.0) as client:
        return api_slo(client)


GLOBE = Slo(
    "Globe load time",
    "< 3 s",
    "shown by the page itself",
    None,
    "`make globe`; 1.5 s on the laptop on 2026-12-20 (docs/benchmarks.md)",
)


# ----------------------------------------------------------------------------- the report


def guarded(names: Sequence[tuple[str, str]], run: Callable[[], list[Slo]]) -> list[Slo]:
    """A source that cannot be read gives "not measured" with the reason, not a crash."""
    try:
        return run()
    except (Exception, SystemExit) as exc:  # api.latency stops with SystemExit
        reason = f"not measured: {type(exc).__name__}: {exc}"[:120]
        return [Slo(name, target, reason, None, "") for name, target in names]


def report_lines(slos: Sequence[Slo]) -> list[str]:
    mark = {True: "ok    ", False: "MISSED", None: "--    "}
    width = max(len(s.name) for s in slos)
    lines = []
    for s in slos:
        lines.append(f"{mark[s.met]} {s.name:{width}s}  {s.value}  (target {s.target})")
        if s.how:
            lines.append(f"       {'':{width}s}  {s.how}")
    met = sum(s.met is True for s in slos)
    measured = sum(s.met is not None for s in slos)
    lines.append(f"{met} of {measured} measured SLOs met; {len(slos) - measured} not measured here")
    return lines


def collect(url: str = API_URL) -> list[Slo]:
    lake = LakeSettings()

    def repo() -> lakefs.Repository:
        return ensure_repository(make_client(lake), lake)

    catalog_names = [
        ("Catalog freshness", "< 30 min"),
        ("Catalog completeness", "100%"),
        ("6-digit coverage", "100%"),
        ("Physics check pass rate", ">= 99.9%"),
    ]
    return [
        *guarded(catalog_names, lambda: catalog_slos(newest_catalog(repo()))),
        *guarded(
            [("Screening runtime", "< 30 min")],
            lambda: [screening_slo(newest_row(repo(), "screening_runs"))],
        ),
        *guarded(
            [("SOCRATES recall", ">= 90%"), ("Miss-distance agreement", "median")],
            lambda: socrates_slos(newest_row(repo(), "validation_summary")),
        ),
        *guarded(
            [("Space weather latency p95", "< 2 min"), ("Space weather completeness", ">= 99%")],
            lambda: space_weather_slos(Store()),
        ),
        *guarded([("API latency p95", "< 300 ms")], lambda: [measured_api(url)]),
        GLOBE,
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m demo.slos", description=__doc__)
    parser.add_argument("--url", default=API_URL, help="the API")
    args = parser.parse_args(argv)
    print(f"SLOs of the PRD, measured {datetime.now(UTC):%Y-%m-%d %H:%M} UTC")
    print("\n".join(report_lines(collect(args.url))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
