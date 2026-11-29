"""Migration report (FR-CAT6) is written on the ingest branch and compared with the last merge."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import lakefs
import pytest

from ingest.celestrak import CelesTrakClient, StateStore
from ingest.lake import get_object
from ingest.migration import migration_report_path
from ingest.run import ingest_gp
from tests.factories import omm_record
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current


BASE = list(range(1, 41))  # enough objects that one new one stays within DQ-01's ±5%


def body(*ids: int) -> bytes:
    return json.dumps([omm_record(NORAD_CAT_ID=i) for i in [*BASE, *ids]]).encode()


def test_report_is_merged_and_tracks_changes(repo: lakefs.Repository, tmp_path: Path) -> None:
    bodies = [body(100123, 345678), body(100123, 345678, 100124)]
    http = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=bodies.pop(0)))
    )
    clock = Clock()
    client = CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=clock)

    first = ingest_gp(["g"], client=client, repo=repo, now=clock)
    assert first.branch is not None
    assert first.migration_path == migration_report_path(first.branch)
    assert audit_and_publish(repo, first.branch, now=T0).merged

    clock.current += timedelta(hours=2, minutes=5)
    second = ingest_gp(["g"], client=client, repo=repo, now=clock)
    assert second.branch is not None
    published = audit_and_publish(repo, second.branch, now=clock.current)
    assert published.merged, published.blocked_reason

    main = repo.branch("main")
    report = json.loads(get_object(main, migration_report_path(second.branch)))
    assert (report["objects"], report["six_digit"], report["beyond_alpha5"]) == (43, 3, 1)
    assert report["previous_run_id"] == first.branch
    assert report["new_six_digit"] == [100124]
    assert report["gone_six_digit"] == []
