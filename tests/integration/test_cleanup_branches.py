"""Branch cleanup against a real lakeFS repository."""

from __future__ import annotations

from datetime import UTC, datetime

import lakefs
import pytest

from ingest.lake import put_object
from validate.cleanup import Action, cleanup

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def branch_with_data(repo: lakefs.Repository, name: str) -> lakefs.Branch:
    branch = repo.branch(name).create(source_reference="main")
    put_object(branch, f"bronze/gp/test/{name}.json", b"[]", "application/json")
    branch.commit(message=f"test data for {name}")
    return branch


def test_cleanup_applies_the_retention_rules(repo: lakefs.Repository) -> None:
    merged = branch_with_data(repo, "ingest-celestrak-20261210T100000Z")
    merged.merge_into(repo.branch("main"))
    branch_with_data(repo, "ingest-celestrak-20261209T100000Z")  # recent, blocked
    branch_with_data(repo, "ingest-celestrak-20261120T100000Z")  # old, blocked
    branch_with_data(repo, "experiment")  # not an ingest branch

    preview = cleanup(repo, now=NOW, dry_run=True)
    assert {d.branch for d in preview if d.action is Action.DELETE} == {
        "ingest-celestrak-20261210T100000Z",
        "ingest-celestrak-20261120T100000Z",
    }
    assert len({b.id for b in repo.branches()}) == 5, "dry run must not delete"

    cleanup(repo, now=NOW)

    assert {b.id for b in repo.branches()} == {
        "main",
        "experiment",
        "ingest-celestrak-20261209T100000Z",
    }
