"""One CelesTrak ingest run: fetch groups, write bronze and silver on a new branch.

A run fetches every requested group (each under its own politeness limit), drops downloads
that are byte-identical to the latest snapshot on main, and writes the rest to a single branch
`ingest-celestrak-{snapshot_id}`: raw bronze, upserted silver element sets and a quarantine of
unparseable records, all in one commit. Validation and merge are separate steps.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

import lakefs
import pyarrow as pa

from ingest.bronze import BronzeWrite, latest_bronze_sha256, sha256_hex, snapshot_id, write_bronze
from ingest.celestrak import (
    DEFAULT_STATE_PATH,
    CelesTrakClient,
    Fetched,
    NotModified,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from ingest.lake import LakeSettings, ensure_repository, make_client
from ingest.omm import deduplicate
from ingest.silver import SilverWrite, parse_snapshot, upsert_elements, write_quarantine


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


def ingest_gp(
    groups: Sequence[str],
    *,
    client: CelesTrakClient,
    repo: lakefs.Repository,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    default_branch: str = "main",
) -> RunResult:
    """Fetch `groups` and commit changed downloads to a new ingest branch.

    Refusals from CelesTrak propagate (`SourceRefusedError`, `SourceBlockedError`) before any
    branch is created, so a refused run leaves the lake untouched.
    """
    if not groups:
        raise ValueError("at least one group is required")
    run_id = f"ingest-celestrak-{snapshot_id(now())}"

    # Fail on an unreachable lake before spending this cycle's CelesTrak download.
    main = repo.branch(default_branch)
    main.head.get_commit()

    fetched: list[Fetched] = []
    not_modified: list[str] = []
    skipped: list[Skipped] = []
    for group in groups:
        outcome = client.fetch_group(group)
        if isinstance(outcome, Fetched):
            fetched.append(outcome)
        elif isinstance(outcome, NotModified):
            not_modified.append(group)
        else:
            skipped.append(outcome)

    changed = [f for f in fetched if latest_bronze_sha256(main, f.group) != sha256_hex(f.body)]
    unchanged = [f.group for f in fetched if f not in changed]
    if not changed:
        return RunResult(
            run_id,
            RunStatus.NOTHING_NEW,
            unchanged=unchanged,
            not_modified=not_modified,
            skipped=skipped,
        )

    branch = repo.branch(run_id).create(source_reference=default_branch)
    written = [write_bronze(branch, f, run_id) for f in changed]

    parsed = [parse_snapshot(f) for f in changed]
    quarantine_paths = [
        path
        for f, snapshot in zip(changed, parsed, strict=True)
        if (path := write_quarantine(branch, f, snapshot.quarantine)) is not None
    ]
    quarantined_rows = sum(snapshot.quarantine.num_rows for snapshot in parsed)
    new_rows = deduplicate(pa.concat_tables([snapshot.elements for snapshot in parsed]))
    silver = upsert_elements(branch, new_rows)

    commit = branch.commit(
        message=f"ingest(celestrak): {', '.join(w.group for w in written)}",
        metadata={
            "run_id": run_id,
            "source": "celestrak",
            "groups": ",".join(w.group for w in written),
            "bronze_objects": str(len(written)),
            "bronze_bytes": str(sum(w.size_bytes for w in written)),
            "silver_rows_in": str(silver.rows_in),
            "silver_rows_added": str(silver.rows_added),
            "silver_partitions": str(len(silver.partitions)),
            "quarantined_rows": str(quarantined_rows),
        },
    )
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
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest.run", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    gp = sub.add_parser("gp", help="ingest CelesTrak GP groups")
    gp.add_argument("groups", nargs="+")
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    try:
        result = ingest_gp(
            args.groups, client=CelesTrakClient(StateStore(DEFAULT_STATE_PATH)), repo=repo
        )
    except (SourceBlockedError, SourceRefusedError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except TransientError as exc:
        print(f"TRANSIENT: {exc}", file=sys.stderr)
        return 3

    print(f"{result.run_id}: {result.status}")
    for w in result.written:
        print(f"  wrote     {w.group}: {w.size_bytes} bytes -> {w.path}")
    if result.silver:
        print(
            f"  silver    {result.silver.rows_in} rows in, {result.silver.rows_added} new, "
            f"{len(result.silver.partitions)} partitions"
        )
    if result.quarantined_rows:
        print(f"  QUARANTINED {result.quarantined_rows} rows: {', '.join(result.quarantine_paths)}")
    for group in result.unchanged:
        print(f"  unchanged {group}: identical to latest snapshot on main")
    for group in result.not_modified:
        print(f"  not modified {group}")
    for s in result.skipped:
        print(f"  skipped   {s.group}: {s.reason}")
    if result.commit_id:
        print(f"  branch {result.branch} commit {result.commit_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
