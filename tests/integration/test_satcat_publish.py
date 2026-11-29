"""SATCAT write-audit-publish: merged with SATCAT-only checks and no event; shrinking is blocked."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import lakefs
import pytest

from ingest.celestrak import CelesTrakClient, StateStore
from ingest.lake import get_object
from ingest.run import RunStatus, ingest_satcat
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import from_parquet
from tests.test_satcat import DEBRIS, ISS, SIX_DIGIT, csv
from validate.events import CatalogMerged, Emitted
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = T0

    def __call__(self) -> datetime:
        return self.current


def client(tmp_path: Path, clock: Clock, bodies: list[bytes]) -> CelesTrakClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/pub/satcat.csv"
        return httpx.Response(200, content=bodies.pop(0))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=clock)


def never(event: CatalogMerged) -> Emitted:
    raise AssertionError(f"SATCAT merge must not announce: {event}")


def test_satcat_is_merged_without_an_event(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    run = ingest_satcat(
        client=client(tmp_path, clock, [csv(ISS, SIX_DIGIT, DEBRIS)]), repo=repo, now=clock
    )
    assert run.status is RunStatus.COMMITTED
    assert run.branch is not None

    result = audit_and_publish(repo, run.branch, now=T0, notify=never)

    assert result.merged, result.blocked_reason
    assert result.event is None
    assert {(r.check, r.subject) for r in result.report.results} == {
        ("DQ-01", "satcat"),
        ("DQ-02", "satcat"),
        ("DQ-09", "satcat"),
    }
    main = repo.branch("main")
    assert main.object("bronze/satcat/20261129T110000Z.csv").exists()
    satcat = from_parquet(get_object(main, SILVER_SATCAT_PATH), SATCAT_SCHEMA)
    assert set(satcat.column("norad_id").to_pylist()) == {25544, 31141, 100123}
    report = json.loads(get_object(main, result.report_path))
    assert report["passed"] is True


def test_shrinking_satcat_is_blocked(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    satcat = client(tmp_path, clock, [csv(ISS, SIX_DIGIT, DEBRIS), csv(ISS, DEBRIS)])
    first = ingest_satcat(client=satcat, repo=repo, now=clock)
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=T0).merged

    clock.current += timedelta(days=1, minutes=5)
    second = ingest_satcat(client=satcat, repo=repo, now=clock)
    assert second.branch is not None
    result = audit_and_publish(repo, second.branch, now=clock.current)

    assert not result.merged
    failed = {r.check for r in result.report.blocking_failures}
    assert failed == {"DQ-01", "DQ-09"}
    main_rows = from_parquet(get_object(repo.branch("main"), SILVER_SATCAT_PATH), SATCAT_SCHEMA)
    assert main_rows.num_rows == 3


def test_same_catalog_next_day_is_nothing_new(repo: lakefs.Repository, tmp_path: Path) -> None:
    clock = Clock()
    body = csv(ISS, SIX_DIGIT)
    satcat = client(tmp_path, clock, [body, body])
    first = ingest_satcat(client=satcat, repo=repo, now=clock)
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=T0).merged

    clock.current += timedelta(days=1, minutes=5)
    assert ingest_satcat(client=satcat, repo=repo, now=clock).status is RunStatus.NOTHING_NEW
