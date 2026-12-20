"""Where the alerts read from: a lakeFS repository and QuestDB tables of the test."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import lakefs
import pytest

from alerts.check import blocked_branches, last_catalog_merge, space_weather_now, unscreened_catalog
from ingest.lake import put_object
from screening.tables import table_path
from spaceweather.store import SCHEMA, Store

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def store() -> Iterator[Store]:
    test_store = Store(table_prefix=f"test_{uuid.uuid4().hex[:8]}_")
    test_store.create_tables()
    yield test_store
    for name in SCHEMA:
        test_store.query(f"DROP TABLE {test_store.table(name)}")


def commit(branch: lakefs.Branch, path: str, metadata: dict[str, str]) -> None:
    put_object(branch, path, b"{}", "application/json")
    branch.commit(message=f"test {path}", metadata=metadata)


def test_newest_catalog_merge_and_blocked_branches(repo: lakefs.Repository) -> None:
    main = repo.branch("main")
    assert last_catalog_merge(repo) is None

    catalog = repo.branch("ingest-spacetrack-20261220T080000Z").create(source_reference="main")
    commit(catalog, "bronze/a.json", {"run_id": catalog.id, "passed": "true"})
    before = datetime.now(UTC).replace(microsecond=0)
    catalog.merge_into(main, message="publish", metadata={"run_id": catalog.id, "report": "r.json"})
    commit(
        main, "gold/screening.json", {"run_id": "screening-x", "report": "s.json"}
    )  # not a catalog

    merged = last_catalog_merge(repo)
    assert merged is not None
    assert before - timedelta(seconds=1) <= merged <= datetime.now(UTC) + timedelta(seconds=1)

    blocked = repo.branch("ingest-spacetrack-20261220T100000Z").create(source_reference="main")
    commit(blocked, "bronze/b.json", {"run_id": blocked.id, "passed": "false"})
    waiting = repo.branch("ingest-satcat-20261220T100000Z").create(source_reference="main")
    commit(
        waiting, "bronze/c.json", {"run_id": waiting.id, "passed": "true"}
    )  # not audited as blocked
    other = repo.branch("experiment").create(source_reference="main")
    commit(other, "bronze/d.json", {"passed": "false"})  # not an ingest branch

    assert blocked_branches(repo) == ["ingest-spacetrack-20261220T100000Z"]


def test_newest_solar_wind_row_and_kp(store: Store) -> None:
    assert space_weather_now(store) == (None, None)

    published = NOW.isoformat()
    wind = [
        {
            "ts": (NOW - timedelta(minutes=m)).isoformat(),
            "source": "SOLAR1",
            "speed": 400.0,
            "density": 1.0,
            "temperature": 1e5,
            "active": True,
            "quality": 0,
            "published_at": published,
        }
        for m in (3, 12)
    ]
    kp = [
        {
            "ts": (NOW - timedelta(hours=h)).isoformat(),
            "source": "GFZ",
            "kp": value,
            "stations": 8,
            "definitive": False,
            "published_at": published,
        }
        for h, value in ((3, 5.33), (6, 2.0))
    ]
    store.write([("solar_wind_plasma", row) for row in wind] + [("kp_index", row) for row in kp])

    for _ in range(50):  # writes become visible a moment after they are stored
        newest, latest_kp = space_weather_now(store)
        if newest is not None and latest_kp is not None:
            break
        time.sleep(0.1)
    assert newest == NOW - timedelta(minutes=3)
    assert latest_kp == (NOW - timedelta(hours=3), 5.33)


def test_newest_catalog_without_a_screening(repo: lakefs.Repository) -> None:
    main = repo.branch("main")
    assert unscreened_catalog(repo) is None

    for stamp in ("20261220T080000Z", "20261220T100000Z"):
        catalog = repo.branch(f"ingest-spacetrack-{stamp}").create(source_reference="main")
        commit(catalog, f"bronze/gp/spacetrack-gp/{stamp}.json", {"run_id": catalog.id})
        catalog.merge_into(
            main, message="publish", metadata={"run_id": catalog.id, "report": "r.json"}
        )
    commit(main, table_path("screening_runs", "20261220T080000Z"), {"run_id": "screening-a"})

    found = unscreened_catalog(repo)
    assert found is not None
    assert found[1] == "20261220T100000Z"

    commit(main, table_path("screening_runs", "20261220T100000Z"), {"run_id": "screening-b"})
    assert unscreened_catalog(repo) is None
