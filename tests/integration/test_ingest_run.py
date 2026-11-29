"""End-to-end bronze ingest against the real lake, with CelesTrak replaced by a fake.

The fake serves the real CelesTrak fixture, so bytes, hashing and lakeFS metadata are exercised
exactly as in production without touching CelesTrak.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import lakefs
import pytest

from ingest.bronze import sha256_hex
from ingest.celestrak import CelesTrakClient, SourceRefusedError, StateStore
from ingest.lake import get_object
from ingest.run import RunStatus, ingest_gp

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "celestrak" / "last-30-days.json"
T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current += delta


def serve(body: bytes, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body)

    return handler


def client_for(
    tmp_path: Path, clock: Clock, handler: Callable[[httpx.Request], httpx.Response]
) -> CelesTrakClient:
    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return CelesTrakClient(StateStore(tmp_path / "state.json"), http=http, now=clock)


def branch_ids(repo: lakefs.Repository) -> set[str]:
    return {branch.id for branch in repo.branches()}


def test_first_run_commits_raw_bytes_with_provenance(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    body = FIXTURE.read_bytes()
    clock = Clock()

    result = ingest_gp(
        ["last-30-days"], client=client_for(tmp_path, clock, serve(body)), repo=repo, now=clock
    )

    assert result.status is RunStatus.COMMITTED
    assert result.branch == "ingest-celestrak-20261129T093000Z"
    [written] = result.written
    assert written.path == "bronze/gp/last-30-days/20261129T093000Z.json"

    branch = repo.branch(result.branch)
    assert get_object(branch, written.path) == body
    metadata = branch.object(written.path).stat().metadata or {}
    assert metadata["sha256"] == sha256_hex(body)
    assert metadata["run_id"] == result.run_id
    assert metadata["source_url"].startswith("https://celestrak.org/NORAD/elements/gp.php?")

    commit = branch.head.get_commit()
    assert commit.id == result.commit_id
    commit_metadata = commit.metadata or {}
    assert commit_metadata["run_id"] == result.run_id
    assert commit_metadata["groups"] == "last-30-days"

    assert not repo.branch("main").object(written.path).exists(), "ingest must not touch main"


def test_identical_download_after_merge_creates_no_branch(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    body = FIXTURE.read_bytes()
    clock = Clock()
    client = client_for(tmp_path, clock, serve(body))
    first = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)
    assert first.branch is not None
    repo.branch(first.branch).merge_into(repo.branch("main"))
    branches_before = branch_ids(repo)

    clock.advance(timedelta(hours=2))
    second = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)

    assert second.status is RunStatus.NOTHING_NEW
    assert second.unchanged == ["last-30-days"]
    assert branch_ids(repo) == branches_before


def test_changed_download_after_merge_is_committed(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    bodies = iter([FIXTURE.read_bytes(), FIXTURE.read_bytes() + b"\n"])

    def changing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=next(bodies))

    client = client_for(tmp_path, clock, changing)
    first = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)
    assert first.branch is not None
    repo.branch(first.branch).merge_into(repo.branch("main"))

    clock.advance(timedelta(hours=2))
    second = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)

    assert second.status is RunStatus.COMMITTED
    assert second.branch == "ingest-celestrak-20261129T113000Z"


def test_run_inside_the_cycle_is_skipped(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    client = client_for(tmp_path, clock, serve(FIXTURE.read_bytes()))
    ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)

    clock.advance(timedelta(minutes=30))
    again = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)

    assert again.status is RunStatus.NOTHING_NEW
    assert [s.group for s in again.skipped] == ["last-30-days"]


def test_refusal_leaves_the_lake_untouched(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    branches_before = branch_ids(repo)

    with pytest.raises(SourceRefusedError):
        ingest_gp(
            ["last-30-days"],
            client=client_for(tmp_path, clock, serve(b"", 403)),
            repo=repo,
            now=clock,
        )

    assert branch_ids(repo) == branches_before
