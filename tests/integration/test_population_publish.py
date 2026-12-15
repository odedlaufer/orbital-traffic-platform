"""Population analytics from merged catalog and SATCAT to merged gold tables."""

from __future__ import annotations

import io
import json
from csv import DictReader
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import lakefs
import pyarrow.parquet as pq
import pytest
from pydantic import SecretStr

from analytics.export import export
from analytics.population import AnalyticsError, analyse_population
from ingest.celestrak import CelesTrakClient, StateStore
from ingest.lake import get_object
from ingest.run import ingest_satcat, ingest_spacetrack
from ingest.spacetrack import SpaceTrackClient, SpaceTrackSettings
from tests.factories import omm_record
from tests.test_satcat import DEBRIS, ISS, SIX_DIGIT, csv
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 15, 8, 1, tzinfo=UTC)


def publish_catalog(repo: lakefs.Repository, tmp_path: Path, at: datetime, *ids: int) -> None:
    epoch = f"{at - timedelta(hours=3):%Y-%m-%dT%H:%M:%S}"
    body = json.dumps([omm_record(NORAD_CAT_ID=i, EPOCH=epoch) for i in ids]).encode()

    def answer(request: httpx.Request) -> httpx.Response:
        login = request.url.path.startswith("/ajaxauth/")
        return httpx.Response(200, content=b"" if login else body)

    settings = SpaceTrackSettings(identity="a", password=SecretStr("b"), base_url="https://st.test")
    http = httpx.Client(base_url="https://st.test", transport=httpx.MockTransport(answer))
    store = StateStore(tmp_path / f"{at:%H%M}.json")
    client = SpaceTrackClient(settings, store, http=http, now=lambda: at, sleep=lambda s: None)
    run = ingest_spacetrack(client=client, repo=repo, now=lambda: at)
    assert run.branch is not None
    assert audit_and_publish(repo, run.branch, now=at).merged


def publish_satcat(repo: lakefs.Repository, tmp_path: Path) -> None:
    body = csv(ISS, SIX_DIGIT, DEBRIS)
    http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)))
    client = CelesTrakClient(StateStore(tmp_path / "c.json"), http=http, now=lambda: T0)
    run = ingest_satcat(client=client, repo=repo, now=lambda: T0)
    assert run.branch is not None
    assert audit_and_publish(repo, run.branch, now=T0).merged


def rows(repo: lakefs.Repository, path: str) -> list[dict[str, Any]]:
    data = get_object(repo.branch("main"), path)
    table: list[dict[str, Any]] = pq.read_table(io.BytesIO(data)).to_pylist()
    return table


def test_snapshot_is_analysed_once_and_merged(
    repo: lakefs.Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AnalyticsError, match="needs a merged"):
        analyse_population(repo)
    publish_catalog(repo, tmp_path, T0, 25544, 31141, 100123)
    publish_satcat(repo, tmp_path)
    source = repo.branch("main").head.get_commit().id

    first = analyse_population(repo, now=T0)

    assert first.merge_commit == repo.branch("main").head.get_commit().id
    assert {b.id for b in repo.branches(prefix="analytics-")} == set()
    [summary] = rows(repo, "gold/catalog_summary/day=2026-12-15/data.parquet")
    assert (summary["objects"], summary["six_digit_objects"], summary["debris"]) == (3, 1, 1)
    assert summary["source_commit"] == source
    assert len(rows(repo, "silver/gp_derived/data.parquet")) == 3
    assert rows(repo, "gold/catalog_growth/data.parquet")[-1]["year"] == 2026

    assert analyse_population(repo, now=T0).merge_commit is None
    with monkeypatch.context() as changed_sql:
        changed_sql.setattr("analytics.population.model_version", lambda: "changed")
        assert analyse_population(repo, now=T0 + timedelta(hours=1)).merge_commit is not None

    # A later snapshot of the same day replaces that day's tables. Object 31141 is gone from the
    # feed but its element set is still in silver.
    publish_catalog(repo, tmp_path, T0 + timedelta(hours=2), 25544, 100123, 7)
    again = analyse_population(repo, now=T0 + timedelta(hours=2))

    assert again.merge_commit is not None
    derived = rows(repo, "silver/gp_derived/data.parquet")
    assert [r["norad_id"] for r in derived] == [7, 25544, 100123]


def test_export_writes_counts_of_the_newest_day_only(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    folder = tmp_path / "data"
    with pytest.raises(LookupError, match="make population"):
        export(repo.branch("main"), folder)
    assert not folder.exists()

    publish_catalog(repo, tmp_path, T0 - timedelta(days=1), 25544, 31141, 100123)
    publish_satcat(repo, tmp_path)
    analyse_population(repo, now=T0)
    publish_catalog(repo, tmp_path, T0, 25544, 31141, 100123)
    analyse_population(repo, now=T0)

    paths = export(repo.branch("main"), folder)

    with (folder / "catalog_summary.csv").open(newline="") as handle:
        [summary] = DictReader(handle)
    assert (summary["day"], summary["objects"]) == ("2026-12-15", "3")
    assert len(paths) == 6
    headers = {name for p in paths for name in p.read_text().splitlines()[0].split(",")}
    assert not headers & {'"norad_id"', '"object_name"', '"mean_motion"', '"epoch"'}
