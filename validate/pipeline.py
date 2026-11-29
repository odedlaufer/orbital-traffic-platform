"""One scheduled run: ingest a source, then audit and publish the branch it created (FR-OR1).

Each Kestra flow runs one of these, e.g. `python -m validate.pipeline spacetrack`. Publishing
takes the branch from the ingest result, so it never picks up an older unmerged branch.

Exit codes (Kestra marks any non-zero exit as a failed execution):

- 0: merged, or nothing new to ingest
- 1: blocked by a check; the branch is kept for inspection
- 2: source refused or blocked; needs review, never retried automatically
- 3: transient network error; the next scheduled cycle is the retry
- 4: merged, but `catalog.merged` was not sent; re-emit it
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

import lakefs

from ingest.lake import LakeSettings, ensure_repository, make_client
from ingest.run import RunResult, ingest_source, run_ingest, source_parser
from validate.events import CatalogMerged, Emitted, emit
from validate.publish import audit_and_publish, print_publish


def ingest_and_publish(
    ingest: Callable[[], RunResult],
    repo: lakefs.Repository,
    notify: Callable[[CatalogMerged], Emitted] | None,
) -> int:
    """Run `ingest`; if it committed a branch, audit and publish exactly that branch."""
    outcome = run_ingest(ingest)
    if isinstance(outcome, int):
        return outcome
    if outcome.branch is None:
        return 0
    return print_publish(audit_and_publish(repo, outcome.branch, notify=notify))


def main(argv: Sequence[str] | None = None) -> int:
    args = source_parser("python -m validate.pipeline", __doc__).parse_args(argv)
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    return ingest_and_publish(lambda: ingest_source(args, repo), repo, notify=emit)


if __name__ == "__main__":
    sys.exit(main())
