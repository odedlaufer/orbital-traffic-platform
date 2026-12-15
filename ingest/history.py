"""GP history backfill for a frozen sample of objects (FR-CAT7, ADR-0007).

Space-Track allows each object's history to be downloaded once, ever. So:

- `sample` picks the objects from SATCAT on main and writes `ingest/history_sample.csv`. The file
  is committed and never regenerated; more objects can only be appended.
- `plan` lists the queries still to send. They are derived from what is already on disk, object by
  object and range by range, so nothing that was downloaded can be requested again.
- `download` sends them, one per minute in one session. Each response is written to
  `data/history/{start}_{end}/{snapshot_id}.json`, with a `.meta.json` sidecar, before the next
  query is sent. The first error stops the run; running it again continues where it stopped.

`make pipeline SOURCE=history` then loads the files into lakeFS (`ingest.history_lake`). Until
they are merged there, `data/history/` is the only copy: never delete it.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched, pairwise
from pathlib import Path

import pyarrow as pa

from ingest.bronze import sha256_hex, snapshot_id
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.landing import atomic_write
from ingest.omm import load_omm_json
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH, is_active
from ingest.silver import from_parquet
from ingest.sources import (
    Fetched,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from ingest.spacetrack import (
    DEFAULT_STATE_PATH,
    HISTORY_STATE_PATH,
    HistoryQuery,
    SpaceTrackClient,
    SpaceTrackSettings,
    block_after_account_refusal,
    unblock_history,
)

SAMPLE_PATH = Path(__file__).with_name("history_sample.csv")
HISTORY_ROOT = Path("data/history")

# Two full years, in half-year ranges. The live catalog takes over from late November 2026.
BOUNDARIES = (
    date(2024, 12, 1),
    date(2025, 6, 1),
    date(2025, 12, 1),
    date(2026, 6, 1),
    date(2026, 12, 1),
)
OBJECTS_PER_QUERY = 50
LEO_MAX_ALTITUDE_KM = 2_000.0

STATIONS = (25544, 48274)  # ISS (ZARYA), CSS (TIANHE)
DEBRIS_CLOUDS = ("FENGYUN 1C DEB", "COSMOS 2251 DEB", "IRIDIUM 33 DEB", "COSMOS 1408 DEB")
STARLINK_OBJECTS = 150
DEBRIS_PER_CLOUD = 40
ROCKET_BODIES = 50
REENTERED_OBJECTS = 50
OTHER_PAYLOADS = 88


@dataclass(frozen=True)
class SampleObject:
    norad_id: int
    cohort: str
    object_name: str


@dataclass(frozen=True)
class HistoryFile:
    """One downloaded response on disk and the query it answers."""

    path: Path
    norad_ids: tuple[int, ...]
    start: date
    end: date
    url: str
    fetched_at: datetime
    rows: int
    size_bytes: int
    sha256: str


# ---------------------------------------------------------------- sample


def select_sample(satcat: pa.Table) -> list[SampleObject]:
    """Pick up to 500 LEO objects in fixed cohorts, spread evenly over perigee altitude.

    The whole orbit must be in LEO: an object on a transfer orbit has a low perigee but spends most
    of its time far above the atmosphere, so its decay cannot be compared by altitude band.
    Deterministic for a given SATCAT. Except for the re-entered cohort, objects were launched
    before the window and are still in orbit, so each has the full two years of history.
    """
    start, end = BOUNDARIES[0], BOUNDARIES[-1]
    leo = [
        row
        for row in satcat.to_pylist()
        if row["launch_date"] is not None
        and row["launch_date"] < start
        and row["perigee_km"] is not None
        and row["apogee_km"] is not None
        and row["apogee_km"] < LEO_MAX_ALTITUDE_KM
        and row["orbit_center"] in (None, "EA")
    ]
    in_orbit = [row for row in leo if row["decay_date"] is None]
    picked: dict[int, SampleObject] = {}

    def take(cohort: str, rows: Iterable[dict[str, object]], count: int) -> None:
        free = [row for row in rows if row["norad_id"] not in picked]
        for row in _evenly_spread(free, count):
            norad_id = int(str(row["norad_id"]))
            picked[norad_id] = SampleObject(norad_id, cohort, str(row["object_name"] or ""))

    def name(row: dict[str, object]) -> str:
        return str(row["object_name"] or "")

    payloads = [r for r in in_orbit if r["object_type"] == "PAY"]
    active = [r for r in payloads if is_active(r["ops_status_code"])]
    take("station", (r for r in payloads if r["norad_id"] in STATIONS), len(STATIONS))
    take("starlink", (r for r in active if name(r).startswith("STARLINK")), STARLINK_OBJECTS)
    for cloud in DEBRIS_CLOUDS:
        cohort = "debris-" + cloud.removesuffix(" DEB").lower().replace(" ", "-")
        take(cohort, (r for r in in_orbit if name(r) == cloud), DEBRIS_PER_CLOUD)
    take("rocket-body", (r for r in in_orbit if r["object_type"] == "R/B"), ROCKET_BODIES)
    reentered = (r for r in leo if r["decay_date"] and start <= r["decay_date"] < end)
    take("reentered", reentered, REENTERED_OBJECTS)
    others = (r for r in active if not name(r).startswith("STARLINK"))
    take("payload", others, OTHER_PAYLOADS)
    return list(picked.values())


def _evenly_spread(rows: list[dict[str, object]], count: int) -> list[dict[str, object]]:
    """`count` rows at even steps through the perigee-sorted list (all rows if fewer)."""
    ordered = sorted(rows, key=lambda r: (float(str(r["perigee_km"])), int(str(r["norad_id"]))))
    if len(ordered) <= count:
        return ordered
    return [ordered[i * len(ordered) // count] for i in range(count)]


def write_sample(sample: Sequence[SampleObject], path: Path = SAMPLE_PATH) -> None:
    if path.exists():
        raise FileExistsError(f"{path} exists; the sample is frozen (ADR-0007)")
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["norad_id", "cohort", "object_name"])
        writer.writerows((o.norad_id, o.cohort, o.object_name) for o in sample)


def read_sample(path: Path = SAMPLE_PATH) -> list[SampleObject]:
    with path.open(newline="") as handle:
        sample = [
            SampleObject(int(row["norad_id"]), row["cohort"], row["object_name"])
            for row in csv.DictReader(handle)
        ]
    if len({o.norad_id for o in sample}) != len(sample):
        raise ValueError(f"{path} lists an object twice")
    return sample


# ---------------------------------------------------------------- store and plan


class HistoryStore:
    """Downloaded responses on local disk, and what they cover."""

    def __init__(self, root: Path = HISTORY_ROOT) -> None:
        self.root = root

    def save(self, query: HistoryQuery, fetched: Fetched, rows: int) -> Path:
        """Write the response, then the sidecar that marks it complete, each atomically."""
        folder = self.root / f"{query.start}_{query.end}"
        folder.mkdir(parents=True, exist_ok=True)
        body_path = folder / f"{snapshot_id(fetched.fetched_at)}.json"
        atomic_write(body_path, fetched.body)
        meta = {
            "norad_ids": list(query.norad_ids),
            "start": query.start.isoformat(),
            "end": query.end.isoformat(),
            "url": fetched.url,
            "fetched_at": fetched.fetched_at.isoformat(),
            "rows": rows,
            "size_bytes": len(fetched.body),
            "sha256": sha256_hex(fetched.body),
        }
        atomic_write(body_path.with_suffix(".meta.json"), json.dumps(meta, indent=2).encode())
        return body_path

    def files(self) -> list[HistoryFile]:
        """Every complete download, oldest range first."""
        files: list[HistoryFile] = []
        for sidecar in sorted(self.root.glob("*/*.meta.json")):
            meta = json.loads(sidecar.read_text())
            files.append(
                HistoryFile(
                    path=sidecar.with_name(sidecar.name.replace(".meta.json", ".json")),
                    norad_ids=tuple(int(i) for i in meta["norad_ids"]),
                    start=date.fromisoformat(meta["start"]),
                    end=date.fromisoformat(meta["end"]),
                    url=meta["url"],
                    fetched_at=datetime.fromisoformat(meta["fetched_at"]),
                    rows=meta["rows"],
                    size_bytes=meta["size_bytes"],
                    sha256=meta["sha256"],
                )
            )
        return files

    def covered(self, start: date, end: date) -> set[int]:
        """Objects whose history in this range is already on disk."""
        return {i for f in self.files() if (f.start, f.end) == (start, end) for i in f.norad_ids}


def plan(sample: Sequence[SampleObject], store: HistoryStore) -> list[HistoryQuery]:
    """Queries still to send: each uncovered (object, range) appears in exactly one."""
    queries: list[HistoryQuery] = []
    for start, end in pairwise(BOUNDARIES):
        covered = store.covered(start, end)
        todo = [o.norad_id for o in sample if o.norad_id not in covered]
        queries += [HistoryQuery(ids, start, end) for ids in batched(todo, OBJECTS_PER_QUERY)]
    return queries


# ---------------------------------------------------------------- download


def download(
    queries: Sequence[HistoryQuery], client: SpaceTrackClient, store: HistoryStore
) -> None:
    """Send `queries` in one session, storing each response before the next is sent."""
    responses = client.fetch_history(queries)
    try:
        for number, (query, fetched) in enumerate(responses, start=1):
            rows = check_response(query, fetched.body)
            path = store.save(query, fetched, rows)
            print(
                f"  {number}/{len(queries)} {query.start}..{query.end} "
                f"{len(query.norad_ids)} objects: {rows} element sets, "
                f"{len(fetched.body) / 1e6:.1f} MB -> {path}",
                flush=True,
            )
    finally:
        responses.close()  # logs out, also after an error


def check_response(query: HistoryQuery, body: bytes) -> int:
    """Row count of a usable response; an unreadable or foreign one is never stored as done."""
    try:
        records = load_omm_json(body)
        returned = {int(record["NORAD_CAT_ID"]) for record in records}
    except (KeyError, TypeError, ValueError) as exc:
        raise TransientError(f"unreadable gp_history response: {exc}") from exc
    foreign = returned - set(query.norad_ids)
    if foreign:
        raise TransientError(f"gp_history returned objects not asked for: {sorted(foreign)[:5]}")
    return len(records)


# ---------------------------------------------------------------- command line


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest.history", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sample", help="pick the sample from SATCAT on main (once)")
    sub.add_parser("plan", help="show what is downloaded and what is left; sends nothing")
    download_cmd = sub.add_parser("download", help="send the remaining queries, one per minute")
    download_cmd.add_argument("--max-queries", type=int, help="stop after this many")
    sub.add_parser("unblock", help="clear a history block after human review")
    args = parser.parse_args(argv)

    if args.command == "unblock":
        unblock_history(StateStore(HISTORY_STATE_PATH))
        print("history backfill unblocked")
        return 0
    if args.command == "sample":
        settings = LakeSettings()
        lake = ensure_repository(make_client(settings), settings).branch(settings.default_branch)
        sample = select_sample(from_parquet(get_object(lake, SILVER_SATCAT_PATH), SATCAT_SCHEMA))
        write_sample(sample)
        _print_cohorts(sample)
        return 0

    sample, store = read_sample(), HistoryStore()
    queries = plan(sample, store)
    if args.command == "plan":
        _print_cohorts(sample)
        done = store.files()
        print(
            f"downloaded: {len(done)} queries, {sum(f.rows for f in done)} element sets, "
            f"{sum(f.size_bytes for f in done) / 1e6:.0f} MB"
        )
        print(f"left: {len(queries)} queries")
        return 0
    return _run_download(queries[: args.max_queries], store)


def _run_download(queries: Sequence[HistoryQuery], store: HistoryStore) -> int:
    if not queries:
        print("nothing left to download")
        return 0
    live = StateStore(DEFAULT_STATE_PATH)
    client = SpaceTrackClient(SpaceTrackSettings(), StateStore(HISTORY_STATE_PATH))
    try:
        download(queries, client, store)
    except (SourceBlockedError, SourceRefusedError) as exc:
        block_after_account_refusal(live, exc)
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except TransientError as exc:
        print(f"STOPPED: {exc}; run again to continue", file=sys.stderr)
        return 3
    return 0


def _print_cohorts(sample: Sequence[SampleObject]) -> None:
    for cohort, count in Counter(o.cohort for o in sample).items():
        print(f"  {cohort:20s} {count:4d}")
    print(f"  {'total':20s} {len(sample):4d}")


if __name__ == "__main__":
    sys.exit(main())
