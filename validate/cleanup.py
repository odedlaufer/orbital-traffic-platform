"""Ingest branch housekeeping (FR-WAP3).

Rules for branches named `ingest-celestrak-{YYYYMMDDTHHMMSSZ}`:

- no changes relative to main (three-dot diff is empty): the branch was merged, or never had
  data -> delete;
- changes not on main and older than 7 days (from the timestamp in the name): a blocked run
  that nobody fixed -> delete; its validation report stays in the commit log;
- otherwise keep (a recent blocked run, still open for inspection).

Branches that do not match the naming pattern are never touched.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import lakefs

from ingest.lake import LakeSettings, ensure_repository, make_client

PREFIX = "ingest-celestrak-"
RETENTION = timedelta(days=7)


class Action(StrEnum):
    DELETE = "delete"
    KEEP = "keep"


@dataclass(frozen=True)
class Decision:
    branch: str
    action: Action
    reason: str


def branch_time(name: str) -> datetime | None:
    """UTC run time encoded in an ingest branch name, or None if the name does not match."""
    if not name.startswith(PREFIX):
        return None
    try:
        return datetime.strptime(name.removeprefix(PREFIX), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def decide(name: str, *, has_changes: bool, now: datetime) -> Decision:
    started = branch_time(name)
    if started is None:
        return Decision(name, Action.KEEP, "name does not match the ingest pattern")
    if not has_changes:
        return Decision(name, Action.DELETE, "no changes relative to main (merged or empty)")
    age = now - started
    if age > RETENTION:
        return Decision(name, Action.DELETE, f"unmerged for {age.days} days (limit 7)")
    return Decision(name, Action.KEEP, f"unmerged, {age.days} days old; kept for inspection")


def cleanup(
    repo: lakefs.Repository,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    default_branch: str = "main",
) -> list[Decision]:
    current = now or datetime.now(UTC)
    main = repo.branch(default_branch)
    decisions: list[Decision] = []
    for branch in repo.branches(prefix=PREFIX):
        has_changes = next(iter(main.diff(branch, max_amount=1)), None) is not None
        decision = decide(branch.id, has_changes=has_changes, now=current)
        if decision.action is Action.DELETE and not dry_run:
            branch.delete()
        decisions.append(decision)
    return decisions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validate.cleanup", description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="list decisions, delete nothing")
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    decisions = cleanup(repo, dry_run=args.dry_run)
    verb = "would delete" if args.dry_run else "deleted"
    for d in decisions:
        label = verb if d.action is Action.DELETE else "kept"
        print(f"  {label:12s} {d.branch}: {d.reason}")
    deleted = sum(d.action is Action.DELETE for d in decisions)
    print(f"{len(decisions)} ingest branches, {deleted} {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
