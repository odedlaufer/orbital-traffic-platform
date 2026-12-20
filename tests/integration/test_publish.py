"""Write-audit-publish end to end: merge, block (CH-2), quarantine (CH-3), conflict."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import lakefs
import pytest

from ingest.celestrak import CelesTrakClient, StateStore
from ingest.lake import get_object
from ingest.omm import SCHEMA, load_omm_json
from ingest.run import ingest_gp
from ingest.silver import SILVER_GP_PREFIX, from_parquet
from validate.events import CatalogMerged, Emitted
from validate.physics import REJECTED_SCHEMA
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "celestrak" / "last-30-days.json"
T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current


def records() -> list[dict[str, Any]]:
    return load_omm_json(FIXTURE.read_bytes())


def by_group(bodies: dict[str, list[bytes]]) -> Callable[[httpx.Request], httpx.Response]:
    """Serve successive bodies per GROUP query parameter."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[request.url.params["GROUP"]].pop(0))

    return handler


def client(tmp_path: Path, clock: Clock, bodies: dict[str, list[bytes]]) -> CelesTrakClient:
    http = httpx.Client(transport=httpx.MockTransport(by_group(bodies)))
    return CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=clock)


def silver_ids(ref: lakefs.Reference) -> set[int]:
    ids: set[int] = set()
    for item in ref.objects(prefix=f"{SILVER_GP_PREFIX}/"):
        if item.path.endswith("/data.parquet"):
            table = from_parquet(get_object(ref, item.path), SCHEMA)
            ids |= {int(i) for i in table.column("norad_id").to_pylist() if i is not None}
    return ids


def test_clean_run_is_merged_with_report(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    body = json.dumps(records()).encode()
    run = ingest_gp(["g"], client=client(tmp_path, clock, {"g": [body]}), repo=repo, now=clock)
    assert run.branch is not None

    result = audit_and_publish(repo, run.branch, now=T0)

    assert result.merged, result.blocked_reason
    main = repo.branch("main")
    assert main.object("bronze/gp/g/20261129T093000Z.json").exists()
    assert silver_ids(main) == {r["NORAD_CAT_ID"] for r in records()}
    report = json.loads(get_object(main, result.report_path))
    assert report["passed"] is True
    merge_metadata = main.head.get_commit().metadata or {}
    assert merge_metadata["run_id"] == run.branch
    assert merge_metadata["report"] == result.report_path


def test_merge_announces_the_merge_commit(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    body = json.dumps(records()).encode()
    run = ingest_gp(["g"], client=client(tmp_path, clock, {"g": [body]}), repo=repo, now=clock)
    assert run.branch is not None
    announced: list[CatalogMerged] = []

    def notify(event: CatalogMerged) -> Emitted:
        announced.append(event)
        return Emitted(stream="CATALOG", seq=1, duplicate=False)

    result = audit_and_publish(repo, run.branch, now=T0, notify=notify)

    assert result.merged
    [event] = announced
    assert event.merge_commit == repo.branch("main").head.get_commit().id
    assert (event.run_id, event.repository) == (run.branch, repo.id)
    assert event.report == result.report_path
    assert result.event_error is None


def test_failed_announcement_keeps_the_merge_and_is_reported(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    clock = Clock()
    body = json.dumps(records()).encode()
    run = ingest_gp(["g"], client=client(tmp_path, clock, {"g": [body]}), repo=repo, now=clock)
    assert run.branch is not None

    def unreachable(event: CatalogMerged) -> Emitted:
        raise ConnectionRefusedError("nats down")

    result = audit_and_publish(repo, run.branch, now=T0, notify=unreachable)

    assert result.merged
    assert result.event_error == "ConnectionRefusedError: nats down"
    assert repo.branch("main").object("bronze/gp/g/20261129T093000Z.json").exists()


@pytest.mark.chaos("CH-2")
def test_half_the_objects_missing_is_blocked_and_main_untouched(
    repo: lakefs.Repository, tmp_path: Path
) -> None:  # CH-2
    clock = Clock()
    full, half = records(), records()[: len(records()) // 2]
    fake = client(tmp_path, clock, {"g": [json.dumps(full).encode(), json.dumps(half).encode()]})
    first = ingest_gp(["g"], client=fake, repo=repo, now=clock)
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=clock.current).merged
    main_head = repo.branch("main").head.get_commit().id

    clock.current += timedelta(hours=2)
    second = ingest_gp(["g"], client=fake, repo=repo, now=clock)
    assert second.branch is not None
    result = audit_and_publish(repo, second.branch, now=clock.current)

    assert not result.merged
    assert result.blocked_reason is not None
    assert "DQ-01" in result.blocked_reason
    assert repo.branch("main").head.get_commit().id == main_head
    assert second.branch in {b.id for b in repo.branches()}
    stored = json.loads(get_object(repo.branch(second.branch), result.report_path))
    assert stored["passed"] is False


def test_reentry_of_a_six_digit_object_does_not_block(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    clock = Clock()
    full = records()
    gone = full[0]["NORAD_CAT_ID"]
    fake = client(
        tmp_path, clock, {"g": [json.dumps(full).encode(), json.dumps(full[1:]).encode()]}
    )
    first = ingest_gp(["g"], client=fake, repo=repo, now=clock)
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=clock.current).merged

    clock.current += timedelta(hours=2)
    second = ingest_gp(["g"], client=fake, repo=repo, now=clock)
    assert second.branch is not None
    result = audit_and_publish(repo, second.branch, now=clock.current)

    assert result.merged, result.blocked_reason
    [dq09] = [r for r in result.report.warnings if r.check == "DQ-09"]
    assert dq09.detail.endswith(f"missing: {gone}")


@pytest.mark.chaos("CH-3")
def test_impossible_orbit_is_quarantined_and_merge_proceeds(
    repo: lakefs.Repository, tmp_path: Path
) -> None:  # CH-3
    clock = Clock()
    rows = records()
    bad_id = rows[0]["NORAD_CAT_ID"]
    rows[0] = {**rows[0], "ECCENTRICITY": 1.2}
    run = ingest_gp(
        ["g"],
        client=client(tmp_path, clock, {"g": [json.dumps(rows).encode()]}),
        repo=repo,
        now=clock,
    )
    assert run.branch is not None

    result = audit_and_publish(repo, run.branch, now=T0)

    assert result.merged, result.blocked_reason
    assert result.physics.rejected == 1
    main = repo.branch("main")
    assert bad_id not in silver_ids(main)
    assert result.physics.quarantine_path is not None
    [quarantined] = from_parquet(
        get_object(main, result.physics.quarantine_path), REJECTED_SCHEMA
    ).to_pylist()
    assert quarantined["norad_id"] == bad_id
    assert quarantined["check"] == "DQ-03"


def test_conflicting_branch_is_not_merged(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    rows = records()
    newer = [{**r, "ELEMENT_SET_NO": r["ELEMENT_SET_NO"] + 1} for r in rows]
    fake = client(
        tmp_path, clock, {"a": [json.dumps(rows).encode()], "b": [json.dumps(newer).encode()]}
    )
    run_a = ingest_gp(["a"], client=fake, repo=repo, now=clock)
    clock.current += timedelta(minutes=1)
    run_b = ingest_gp(["b"], client=fake, repo=repo, now=clock)
    assert run_a.branch is not None
    assert run_b.branch is not None

    assert audit_and_publish(repo, run_a.branch, now=clock.current).merged
    result = audit_and_publish(repo, run_b.branch, now=clock.current)

    assert not result.merged
    assert result.blocked_reason is not None
    assert result.blocked_reason.startswith("merge conflict with main")
