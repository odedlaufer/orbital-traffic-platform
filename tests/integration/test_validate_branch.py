"""Validation of real ingest branches against main, with CelesTrak faked (incl. CH-2)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import lakefs
import pytest

from ingest.celestrak import CelesTrakClient, StateStore
from ingest.omm import load_omm_json
from ingest.run import ingest_gp
from validate.checks import CheckResult, latest_ingest_branch, validate_ingest_branch

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "celestrak" / "last-30-days.json"
T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current


def serving(*bodies: bytes) -> Callable[[httpx.Request], httpx.Response]:
    remaining = list(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=remaining.pop(0))

    return handler


def checks_by_id(report_results: list[CheckResult]) -> dict[str, list[CheckResult]]:
    grouped: dict[str, list[CheckResult]] = {}
    for result in report_results:
        grouped.setdefault(result.check, []).append(result)
    return grouped


def test_first_snapshot_passes_and_latest_branch_is_found(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    clock = Clock()
    http = httpx.Client(transport=httpx.MockTransport(serving(FIXTURE.read_bytes())))
    client = CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=clock)
    run = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)
    assert run.branch is not None

    report = validate_ingest_branch(repo, run.branch, now=T0)

    assert report.passed, report.to_json().decode()
    checks = checks_by_id(report.results)
    assert set(checks) == {"DQ-01", "DQ-02", "DQ-09"}
    assert checks["DQ-02"][0].observed["rows"] > 0
    assert latest_ingest_branch(repo) == run.branch


def test_half_the_objects_missing_blocks_the_merge(repo: lakefs.Repository, tmp_path: Path) -> None:
    records = load_omm_json(FIXTURE.read_bytes())
    full = json.dumps(records).encode()
    half = json.dumps(records[: len(records) // 2]).encode()
    clock = Clock()
    http = httpx.Client(transport=httpx.MockTransport(serving(full, half)))
    client = CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=clock)

    first = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)
    assert first.branch is not None
    repo.branch(first.branch).merge_into(repo.branch("main"))
    clock.current += timedelta(hours=2)
    second = ingest_gp(["last-30-days"], client=client, repo=repo, now=clock)
    assert second.branch is not None

    report = validate_ingest_branch(repo, second.branch, now=clock.current)

    assert not report.passed
    blocked = {r.check for r in report.blocking_failures}
    assert blocked == {"DQ-01", "DQ-09"}
    [warning] = report.warnings
    assert warning.check == "DQ-08"
    assert warning.observed["missing"] == len(records) - len(records) // 2
