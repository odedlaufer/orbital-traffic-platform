"""End-to-end ingest (bronze + silver) against the real lake, with CelesTrak faked.

The fake serves the real CelesTrak fixture, so bytes, hashing and lakeFS metadata are exercised
exactly as in production without touching CelesTrak.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import lakefs
import pytest
from pydantic import SecretStr

from ingest.bronze import sha256_hex
from ingest.celestrak import CelesTrakClient, SourceRefusedError, StateStore
from ingest.lake import get_object
from ingest.omm import SCHEMA, deduplicate, load_omm_json, parse_omm
from ingest.run import RunStatus, ingest_gp, ingest_spacetrack
from ingest.silver import QUARANTINE_SCHEMA, SILVER_GP_PREFIX, from_parquet
from ingest.spacetrack import SpaceTrackClient, SpaceTrackSettings
from tests.factories import omm_record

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


def expected_unique_rows(body: bytes) -> int:
    table = parse_omm(load_omm_json(body), source="celestrak", snapshot_ts=T0).table
    return deduplicate(table).num_rows


def silver_rows(ref: lakefs.Reference) -> int:
    paths = [
        item.path
        for item in ref.objects(prefix=f"{SILVER_GP_PREFIX}/")
        if item.path.endswith("/data.parquet")
    ]
    return sum(from_parquet(get_object(ref, path), SCHEMA).num_rows for path in paths)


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

    expected = expected_unique_rows(body)
    assert result.silver is not None
    assert result.silver.rows_added == expected
    assert silver_rows(branch) == expected
    assert commit_metadata["silver_rows_added"] == str(expected)
    assert result.quarantined_rows == 0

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
    assert second.silver is not None
    assert second.silver.rows_added == 0, "same element sets must not be stored twice"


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


def test_unparseable_records_are_quarantined(repo: lakefs.Repository, tmp_path: Path) -> None:
    records = load_omm_json(FIXTURE.read_bytes())
    bad = omm_record(NORAD_CAT_ID=199999, MEAN_MOTION="not-a-number")
    body = json.dumps([*records, bad]).encode()
    clock = Clock()

    result = ingest_gp(
        ["last-30-days"], client=client_for(tmp_path, clock, serve(body)), repo=repo, now=clock
    )

    assert result.quarantined_rows == 1
    [path] = result.quarantine_paths
    assert path == "silver/gp_quarantine/last-30-days/20261129T093000Z.parquet"
    assert result.branch is not None
    [row] = from_parquet(
        get_object(repo.branch(result.branch), path), QUARANTINE_SCHEMA
    ).to_pylist()
    assert row["norad_id"] == "199999"
    assert "MEAN_MOTION" in row["reason"]
    assert result.silver is not None
    assert result.silver.rows_added == expected_unique_rows(FIXTURE.read_bytes())


def test_spacetrack_catalog_run(repo: lakefs.Repository, tmp_path: Path) -> None:
    """Full-catalog path: Space-Track style records (all values strings) end up in silver."""
    records = [{k: str(v) for k, v in r.items()} for r in load_omm_json(FIXTURE.read_bytes())]
    body = json.dumps(records).encode()

    def space_track(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/ajaxauth/"):
            return httpx.Response(200, text="")
        return httpx.Response(200, content=body)

    clock = Clock()
    settings = SpaceTrackSettings(
        identity="me@example.com", password=SecretStr("pw"), base_url="https://st.test"
    )
    http = httpx.Client(base_url="https://st.test", transport=httpx.MockTransport(space_track))
    client = SpaceTrackClient(
        settings, StateStore(tmp_path / "st.json"), http=http, now=clock, sleep=lambda s: None
    )

    result = ingest_spacetrack(client=client, repo=repo, now=clock)

    assert result.status is RunStatus.COMMITTED
    assert result.branch == "ingest-spacetrack-20261129T093000Z"
    [written] = result.written
    assert written.path == "bronze/gp/spacetrack-gp/20261129T093000Z.json"
    branch = repo.branch(result.branch)
    assert (branch.object(written.path).stat().metadata or {})["source"] == "spacetrack"
    assert silver_rows(branch) == expected_unique_rows(body)
    sources = {
        row["source"]
        for item in branch.objects(prefix=f"{SILVER_GP_PREFIX}/")
        for row in from_parquet(get_object(branch, item.path), SCHEMA)
        .select(["source"])
        .to_pylist()
    }
    assert sources == {"spacetrack"}
