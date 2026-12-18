"""The API on a real lakeFS repository and real QuestDB tables (FR-API1, FR-API2)."""

from __future__ import annotations

import uuid
import warnings
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import lakefs
import pytest

from analytics.population import analyse_population, read_inputs
from api.app import COMMIT_HEADER, LakeFS, create_app
from screening.engine import Settings
from screening.pairs import label_pairs
from screening.parallel import screen
from screening.publish import publish
from screening.run import select_objects
from spaceweather.store import SCHEMA, Store
from tests.integration.test_population_publish import T0, publish_catalog, publish_satcat

with warnings.catch_warnings():  # Starlette asks for httpx2 in its test client; httpx still works
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration


@pytest.fixture
def store() -> Iterator[Store]:
    test_store = Store(table_prefix=f"test_{uuid.uuid4().hex[:8]}_")
    test_store.create_tables()
    yield test_store
    for name in SCHEMA:
        test_store.query(f"DROP TABLE {test_store.table(name)}")


def test_everything_from_one_commit(repo: lakefs.Repository, store: Store, tmp_path: Path) -> None:
    publish_catalog(repo, tmp_path, T0, 25544, 31141, 100123)
    publish_satcat(repo, tmp_path)
    app = create_app(lambda: LakeFS(repo=repo), lambda: store, refresh_s=None)

    with TestClient(app) as client:
        assert client.get("/population").status_code == 503
        assert client.get("/conjunctions").json()["detail"] == "no screening in the lake yet"

        analyse_population(repo, now=T0)
        main = repo.branch("main")
        commit_id = main.head.get_commit().id
        inputs = read_inputs(repo.ref(commit_id), commit_id)
        settings = Settings(inputs.taken_at, hours=1)
        result = screen(select_objects(inputs), settings, workers=1)
        result = replace(result, conjunctions=label_pairs(result.conjunctions, inputs.satcat))
        publish(repo, inputs, settings, result, now=T0)
        client.app.state.served.refresh()  # type: ignore[attr-defined]

        head = main.head.get_commit().id
        health = client.get("/health").json()
        assert (health["commit"], health["objects"]) == (head, 3)
        assert health["screening_catalog"] == health["catalog"] == inputs.gp_snapshot

        iss = client.get("/objects/25544")
        assert iss.headers[COMMIT_HEADER] == head
        assert iss.json()["object_type"] == "PAY"
        assert iss.json()["elements"]["epoch"].startswith(f"{T0 - timedelta(hours=3):%Y-%m-%d}")
        when = (T0 + timedelta(minutes=30)).isoformat()
        where = client.get("/objects/100123/position", params={"t": when}).json()
        assert 300 < where["height_km"] < 600

        found = client.get("/conjunctions", params={"constellations": True}).json()
        assert (found["catalog"], found["total"]) == (
            inputs.gp_snapshot,
            result.conjunctions.num_rows,
        )
        assert client.get("/population").json()["objects"] == 3


def test_newest_space_weather(store: Store) -> None:
    published = "2026-12-15T08:00:30+00:00"
    store.write(
        [
            ("solar_wind_plasma", {"ts": "2026-12-15T07:58:00+00:00", "source": "SOLAR1",
             "speed": 410.0, "density": 4.0, "temperature": 9e4, "active": True, "quality": 0,
             "published_at": published}),
            ("solar_wind_plasma", {"ts": "2026-12-15T07:59:00+00:00", "source": "ACE",
             "speed": 990.0, "density": 4.0, "temperature": 9e4, "active": False, "quality": 0,
             "published_at": published}),
            ("kp_index", {"ts": "2026-12-15T06:00:00+00:00", "source": "noaa", "kp": 6.0,
             "stations": 8, "definitive": False, "published_at": published}),
        ]
    )  # fmt: skip
    store.settle()
    app = create_app(LakeFS, lambda: store, refresh_s=None)

    with TestClient(app) as client:
        body = client.get("/space-weather/latest").json()

    assert (body["solar_wind"]["source"], body["solar_wind"]["speed"]) == ("SOLAR1", 410.0)
    assert body["magnetic_field"] is None
    assert (body["kp"]["kp"], body["kp"]["storm_level"]) == (6.0, "G2 storm")
