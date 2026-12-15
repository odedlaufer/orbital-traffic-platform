"""One ingest run: fetch from a source, write bronze and silver on a new branch.

A run fetches its subjects (CelesTrak groups, or Space-Track's full `gp` catalog; each under the
client's politeness limits), drops downloads that are byte-identical to the latest snapshot on
main, and writes the rest to a single branch `ingest-{source}-{snapshot_id}`: raw bronze, upserted
silver element sets and a quarantine of unparseable records, all in one commit. Validation and
merge are separate steps (`validate.publish`).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

import lakefs
import pyarrow as pa

from ingest import celestrak, spacetrack
from ingest.bronze import (
    BRONZE_SATCAT_PREFIX,
    BronzeWrite,
    latest_bronze_sha256,
    latest_object,
    sha256_hex,
    snapshot_id,
    write_bronze,
)
from ingest.celestrak import CelesTrakClient
from ingest.history import HistoryStore
from ingest.history_lake import not_in_lake, write_history
from ingest.lake import LakeSettings, ensure_repository, make_client
from ingest.landing import Landing
from ingest.migration import MigrationReport, Snapshot, write_migration_report
from ingest.omm import deduplicate
from ingest.satcat import write_satcat
from ingest.silver import SilverWrite, parse_snapshot, upsert_elements, write_quarantine
from ingest.sources import (
    Fetched,
    FetchOutcome,
    NotModified,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from ingest.spacetrack import SpaceTrackClient, SpaceTrackSettings

RUN_ID = re.compile(r"^ingest-(?P<source>[a-z0-9]+)-(?P<ts>\d{8}T\d{6}Z)$")


class RunStatus(StrEnum):
    COMMITTED = "committed"
    NOTHING_NEW = "nothing-new"


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: RunStatus
    branch: str | None = None
    commit_id: str | None = None
    written: list[BronzeWrite] = field(default_factory=list)
    silver: SilverWrite | None = None
    quarantined_rows: int = 0
    quarantine_paths: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    not_modified: list[str] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    migration: MigrationReport | None = None
    migration_path: str | None = None
    replayed: list[str] = field(default_factory=list)


def run_id_for(source: str, at: datetime) -> str:
    return f"ingest-{source}-{snapshot_id(at)}"


def parse_run_id(name: str) -> tuple[str, datetime] | None:
    """(source, UTC start time) from an ingest branch name, or None if it is not one."""
    match = RUN_ID.match(name)
    if match is None:
        return None
    started = datetime.strptime(match["ts"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return match["source"], started


def ingest_snapshots(
    source: str,
    fetch: Callable[[], Iterable[FetchOutcome]],
    *,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
    landing: Landing | None = None,
) -> RunResult:
    """Fetch with `fetch` and commit changed downloads to a new `ingest-{source}-*` branch.

    Refusals propagate (`SourceRefusedError`, `SourceBlockedError`) before any branch is
    created, so a refused run leaves the lake untouched.

    With `landing`, each download is saved to disk as soon as it arrives and removed once
    committed (or found identical to main); downloads left by an interrupted run are replayed
    instead of fetching.
    """
    run_id = run_id_for(source, now())

    # Fail on an unreachable lake before spending this cycle's download.
    main = repo.branch(default_branch)
    main.head.get_commit()

    replayed = landing.pending(source) if landing is not None else []
    outcomes: Iterable[FetchOutcome] = replayed or fetch()

    fetched: list[Fetched] = []
    not_modified: list[str] = []
    skipped: list[Skipped] = []
    for outcome in outcomes:
        if isinstance(outcome, Fetched):
            if landing is not None and not replayed:
                landing.save(source, outcome)
            fetched.append(outcome)
        elif isinstance(outcome, NotModified):
            not_modified.append(outcome.group)
        else:
            skipped.append(outcome)

    changed = [f for f in fetched if latest_bronze_sha256(main, f.group) != sha256_hex(f.body)]
    unchanged = [f.group for f in fetched if f not in changed]
    if not changed:
        _settle(landing, source, fetched)
        return RunResult(
            run_id,
            RunStatus.NOTHING_NEW,
            unchanged=unchanged,
            not_modified=not_modified,
            skipped=skipped,
            replayed=[f.group for f in replayed],
        )

    branch = repo.branch(run_id).create(source_reference=default_branch)
    written = [write_bronze(branch, f, run_id, source) for f in changed]

    parsed = [parse_snapshot(f, source) for f in changed]
    quarantine_paths = [
        path
        for f, snapshot in zip(changed, parsed, strict=True)
        if (path := write_quarantine(branch, f, snapshot.quarantine)) is not None
    ]
    quarantined_rows = sum(snapshot.quarantine.num_rows for snapshot in parsed)
    new_rows = deduplicate(pa.concat_tables([snapshot.elements for snapshot in parsed]))
    silver = upsert_elements(branch, new_rows)
    groups = [w.group for w in written]
    migration_path, migration = write_migration_report(
        branch,
        main,
        new_rows,
        Snapshot(run_id, source, groups, max(f.fetched_at for f in changed)),
    )

    commit = branch.commit(
        message=f"ingest({source}): {', '.join(groups)}",
        metadata={
            "run_id": run_id,
            "source": source,
            "groups": ",".join(groups),
            "bronze_objects": str(len(written)),
            "bronze_bytes": str(sum(w.size_bytes for w in written)),
            "silver_rows_in": str(silver.rows_in),
            "silver_rows_added": str(silver.rows_added),
            "silver_partitions": str(len(silver.partitions)),
            "quarantined_rows": str(quarantined_rows),
            "six_digit_objects": str(migration.six_digit),
        },
    )
    _settle(landing, source, fetched)
    return RunResult(
        run_id,
        RunStatus.COMMITTED,
        branch=run_id,
        commit_id=commit.get_commit().id,
        written=written,
        silver=silver,
        quarantined_rows=quarantined_rows,
        quarantine_paths=quarantine_paths,
        unchanged=unchanged,
        not_modified=not_modified,
        skipped=skipped,
        migration=migration,
        migration_path=migration_path,
        replayed=[f.group for f in replayed],
    )


def _settle(landing: Landing | None, source: str, fetched: Sequence[Fetched]) -> None:
    """Drop landed downloads that are now in lakeFS or identical to main."""
    if landing is not None:
        for f in fetched:
            landing.discard(source, f)


def ingest_satcat(
    *,
    client: CelesTrakClient,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
    landing: Landing | None = None,
) -> RunResult:
    """Ingest CelesTrak's SATCAT (FR-CAT5) onto an `ingest-satcat-*` branch.

    With `landing`, behaves like `ingest_snapshots`: the download is saved before anything
    else, and a download left by an interrupted run is replayed instead of fetching.
    """
    run_id = run_id_for("satcat", now())
    main = repo.branch(default_branch)
    main.head.get_commit()

    replayed = landing.pending("satcat")[:1] if landing is not None else []
    outcome = replayed[0] if replayed else client.fetch_satcat()
    if isinstance(outcome, Fetched) and landing is not None and not replayed:
        landing.save("satcat", outcome)
    if isinstance(outcome, Skipped):
        return RunResult(run_id, RunStatus.NOTHING_NEW, skipped=[outcome])
    if isinstance(outcome, NotModified):
        return RunResult(run_id, RunStatus.NOTHING_NEW, not_modified=[outcome.group])
    latest = latest_object(main, f"{BRONZE_SATCAT_PREFIX}/", ".csv")
    if latest is not None and (main.object(latest).stat().metadata or {}).get(
        "sha256"
    ) == sha256_hex(outcome.body):
        _settle(landing, "satcat", [outcome])
        return RunResult(
            run_id,
            RunStatus.NOTHING_NEW,
            unchanged=[outcome.group],
            replayed=[f.group for f in replayed],
        )

    branch = repo.branch(run_id).create(source_reference=default_branch)
    written = write_bronze(branch, outcome, run_id, "celestrak")
    satcat = write_satcat(branch, outcome)
    commit = branch.commit(
        message=(
            f"ingest(satcat): {satcat.rows} objects"
            if satcat.path
            else "ingest(satcat): unreadable payload"
        ),
        metadata={
            "run_id": run_id,
            "source": "satcat",
            "groups": "satcat",
            "bronze_objects": "1",
            "bronze_bytes": str(written.size_bytes),
            "satcat_rows": str(satcat.rows),
            "satcat_previous_rows": str(satcat.previous_rows),
            "quarantined_rows": str(satcat.rejected),
        },
    )
    _settle(landing, "satcat", [outcome])
    return RunResult(
        run_id,
        RunStatus.COMMITTED,
        branch=run_id,
        commit_id=commit.get_commit().id,
        written=[written],
        silver=SilverWrite(
            partitions=[satcat.path],
            rows_in=satcat.rows,
            rows_added=satcat.rows - satcat.previous_rows,
        )
        if satcat.path
        else None,
        quarantined_rows=satcat.rejected,
        quarantine_paths=[satcat.quarantine_path] if satcat.quarantine_path else [],
        replayed=[f.group for f in replayed],
    )


def ingest_history(
    *,
    store: HistoryStore,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
) -> RunResult:
    """Load downloaded GP history that is not on main yet (FR-CAT7); contacts no source."""
    run_id = run_id_for("history", now())
    files = not_in_lake(store.files(), repo.branch(default_branch))
    if not files:
        return RunResult(run_id, RunStatus.NOTHING_NEW)

    branch = repo.branch(run_id).create(source_reference=default_branch)
    history = write_history(branch, files, run_id)
    commit = branch.commit(
        message=f"ingest(history): {history.silver.rows_in} element sets",
        metadata={
            "run_id": run_id,
            "source": "history",
            "groups": "gp-history",
            "bronze_objects": str(len(history.bronze)),
            "bronze_bytes": str(sum(w.size_bytes for w in history.bronze)),
            "downloaded_rows": str(history.downloaded_rows),
            "silver_rows_in": str(history.silver.rows_in),
            "silver_rows_added": str(history.silver.rows_added),
            "silver_partitions": str(len(history.silver.partitions)),
            "quarantined_rows": str(history.quarantined_rows),
        },
    )
    return RunResult(
        run_id,
        RunStatus.COMMITTED,
        branch=run_id,
        commit_id=commit.get_commit().id,
        written=history.bronze,
        silver=history.silver,
        quarantined_rows=history.quarantined_rows,
        quarantine_paths=history.quarantine_paths,
    )


def ingest_gp(
    groups: Sequence[str],
    *,
    client: CelesTrakClient,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
    landing: Landing | None = None,
) -> RunResult:
    """Ingest CelesTrak GP groups (cross-check / fallback path)."""
    if not groups:
        raise ValueError("at least one group is required")
    return ingest_snapshots(
        "celestrak",
        # A generator, so each group is landed before the next request is made.
        lambda: (client.fetch_group(group) for group in groups),
        repo=repo,
        now=now,
        default_branch=default_branch,
        landing=landing,
    )


def ingest_spacetrack(
    *,
    client: SpaceTrackClient,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
    landing: Landing | None = None,
) -> RunResult:
    """Ingest the full GP catalog from Space-Track (the catalog source, ADR-0006)."""
    return ingest_snapshots(
        "spacetrack",
        lambda: [client.fetch_gp()],
        repo=repo,
        now=now,
        default_branch=default_branch,
        landing=landing,
    )


EXIT_REFUSED = 2
EXIT_TRANSIENT = 3


def source_parser(prog: str, description: str | None) -> argparse.ArgumentParser:
    """Command line shared by `ingest.run` and `validate.pipeline`: which source to ingest."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
    sub = parser.add_subparsers(dest="source", required=True)
    sub.add_parser("spacetrack", help="full GP catalog from Space-Track (catalog source)")
    sub.add_parser("satcat", help="CelesTrak SATCAT (daily)")
    sub.add_parser("history", help="load downloaded GP history (no request; see ingest.history)")
    groups = sub.add_parser("celestrak", help="CelesTrak GP groups (cross-check)")
    groups.add_argument("groups", nargs="+")
    return parser


def ingest_source(args: argparse.Namespace, repo: lakefs.Repository) -> RunResult:
    """Run the ingest selected by `source_parser` arguments with the production clients."""
    if args.source == "history":
        return ingest_history(store=HistoryStore(), repo=repo)
    landing = Landing()
    if args.source == "spacetrack":
        client = SpaceTrackClient(SpaceTrackSettings(), StateStore(spacetrack.DEFAULT_STATE_PATH))
        return ingest_spacetrack(client=client, repo=repo, landing=landing)
    celestrak_client = CelesTrakClient(StateStore(celestrak.DEFAULT_STATE_PATH))
    if args.source == "satcat":
        return ingest_satcat(client=celestrak_client, repo=repo, landing=landing)
    return ingest_gp(args.groups, client=celestrak_client, repo=repo, landing=landing)


def run_ingest(ingest: Callable[[], RunResult]) -> RunResult | int:
    """Run `ingest` and print its result; a refusal or transient error becomes an exit code."""
    try:
        result = ingest()
    except (SourceBlockedError, SourceRefusedError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except TransientError as exc:
        print(f"TRANSIENT: {exc}", file=sys.stderr)
        return EXIT_TRANSIENT
    print_result(result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    args = source_parser("python -m ingest.run", __doc__).parse_args(argv)
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    outcome = run_ingest(lambda: ingest_source(args, repo))
    return outcome if isinstance(outcome, int) else 0


def print_result(result: RunResult) -> None:
    print(f"{result.run_id}: {result.status}")
    for group in result.replayed:
        print(f"  replayed  {group}: landed download from an interrupted run (no request made)")
    for w in result.written:
        print(f"  wrote     {w.group}: {w.size_bytes} bytes -> {w.path}")
    if result.silver:
        print(
            f"  silver    {result.silver.rows_in} rows in, {result.silver.rows_added} new, "
            f"{len(result.silver.partitions)} partitions"
        )
    if result.quarantined_rows:
        print(f"  QUARANTINED {result.quarantined_rows} rows: {', '.join(result.quarantine_paths)}")
    if result.migration is not None:
        m = result.migration
        change = (
            ""
            if m.previous_six_digit is None
            else f"; +{len(m.new_six_digit)} -{len(m.gone_six_digit)} since previous"
        )
        print(
            f"  migration {m.six_digit} of {m.objects} objects need 6 digits "
            f"({m.beyond_alpha5} beyond Alpha-5){change} -> {result.migration_path}"
        )
    for group in result.unchanged:
        print(f"  unchanged {group}: identical to latest snapshot on main")
    for group in result.not_modified:
        print(f"  not modified {group}")
    for s in result.skipped:
        print(f"  skipped   {s.group}: {s.reason}")
    if result.commit_id:
        print(f"  branch {result.branch} commit {result.commit_id}")


if __name__ == "__main__":
    sys.exit(main())
