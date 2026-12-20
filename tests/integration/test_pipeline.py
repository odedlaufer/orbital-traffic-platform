"""Scheduled pipeline run (FR-OR1): ingest, then publish exactly the branch that run created."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import lakefs
import pytest

from ingest.celestrak import CelesTrakClient, StateStore
from ingest.run import RunResult, ingest_gp
from tests.factories import omm_record
from validate.events import CatalogMerged, Emitted
from validate.pipeline import ingest_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)
BODY = json.dumps([omm_record(NORAD_CAT_ID=i) for i in range(1, 41)]).encode()


def client(tmp_path: Path, status: int = 200) -> CelesTrakClient:
    http = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, content=BODY))
    )
    return CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=lambda: T0)


def ingest_branches(repo: lakefs.Repository) -> set[str]:
    return {b.id for b in repo.branches() if b.id.startswith("ingest-")}


def test_run_merges_announces_and_then_skips(repo: lakefs.Repository, tmp_path: Path) -> None:
    announced: list[CatalogMerged] = []

    def notify(event: CatalogMerged) -> Emitted:
        announced.append(event)
        return Emitted(stream="CATALOG", seq=1, duplicate=False)

    celestrak = client(tmp_path)

    def run() -> RunResult:
        return ingest_gp(["g"], client=celestrak, repo=repo, now=lambda: T0)

    assert ingest_and_publish(run, repo, notify) == 0
    assert repo.branch("main").object("bronze/gp/g/20261129T093000Z.json").exists()
    [event] = announced

    # Same cycle again: the client skips the download, so no branch and no event.
    branches = ingest_branches(repo)
    assert ingest_and_publish(run, repo, notify) == 0
    assert ingest_branches(repo) == branches
    assert announced == [event]


def test_older_unmerged_branch_is_left_alone(repo: lakefs.Repository, tmp_path: Path) -> None:
    older = ingest_gp(["old"], client=client(tmp_path / "a"), repo=repo, now=lambda: T0)
    assert older.branch is not None
    later = datetime(2026, 11, 29, 11, 30, tzinfo=UTC)

    code = ingest_and_publish(
        lambda: ingest_gp(["g"], client=client(tmp_path / "b"), repo=repo, now=lambda: later),
        repo,
        notify=None,
    )

    assert code == 0
    main = repo.branch("main")
    assert main.object("bronze/gp/g/20261129T093000Z.json").exists()
    assert not main.object("bronze/gp/old/20261129T093000Z.json").exists()
    assert older.branch in ingest_branches(repo)


@pytest.mark.chaos("CH-1")
def test_refusal_exits_2_without_a_branch(repo: lakefs.Repository, tmp_path: Path) -> None:
    refused = client(tmp_path, status=403)

    code = ingest_and_publish(
        lambda: ingest_gp(["g"], client=refused, repo=repo, now=lambda: T0), repo, notify=None
    )

    assert code == 2
    assert ingest_branches(repo) == set()
