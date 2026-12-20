"""Where `make demo` reads from: a lakeFS repository and QuestDB tables of the test."""

from __future__ import annotations

import io
import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import lakefs
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from demo.slos import newest_catalog, newest_row, space_weather_slos
from ingest.lake import put_object
from spaceweather.store import SCHEMA, Store

pytestmark = pytest.mark.integration


@pytest.fixture
def store() -> Iterator[Store]:
    test_store = Store(table_prefix=f"test_{uuid.uuid4().hex[:8]}_")
    test_store.create_tables()
    yield test_store
    for name in SCHEMA:
        test_store.query(f"DROP TABLE {test_store.table(name)}")


def parquet(rows: list[dict[str, object]]) -> bytes:
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    return sink.getvalue()


def test_newest_catalog_report_and_gold_rows(repo: lakefs.Repository) -> None:
    main = repo.branch("main")
    assert newest_catalog(repo) is None
    assert newest_row(repo, "screening_runs") is None

    for stamp, records in (("20261220T080000Z", 1), ("20261220T100000Z", 2)):
        branch = repo.branch(f"ingest-spacetrack-{stamp}").create(source_reference="main")
        report = {
            "results": [
                {"check": "DQ-01", "subject": "spacetrack-gp", "observed": {"records": records}}
            ]
        }
        path = f"_reports/validation/{branch.id}.json"
        put_object(branch, path, json.dumps(report).encode(), "application/json")
        payload = [{"NORAD_CAT_ID": 1, "CREATION_DATE": f"{stamp[:4]}-12-20T{stamp[9:11]}:05:00"}]
        put_object(
            branch,
            f"bronze/gp/spacetrack-gp/{stamp}.json",
            json.dumps(payload).encode(),
            "application/json",
        )
        branch.commit(message="ingest", metadata={"run_id": branch.id, "passed": "true"})
        branch.merge_into(main, message="publish", metadata={"run_id": branch.id, "report": path})
    for snapshot, seconds in (("20261220T080000Z", 100.0), ("20261220T100000Z", 200.0)):
        put_object(
            main,
            f"gold/screening_runs/catalog={snapshot}/data.parquet",
            parquet([{"gp_snapshot": snapshot, "seconds": seconds}]),
            "application/octet-stream",
        )
    main.commit(message="screening", metadata={"run_id": "screening-x", "report": "s.json"})

    found = newest_catalog(repo)
    assert found is not None
    assert found.run_id == "ingest-spacetrack-20261220T100000Z"
    assert found.source_updated == datetime(2026, 12, 20, 10, 5, tzinfo=UTC)
    assert found.observed("DQ-01", "spacetrack-gp") == {"records": 2}
    assert newest_row(repo, "screening_runs") == {
        "gp_snapshot": "20261220T100000Z",
        "seconds": 200.0,
    }


def test_space_weather_delay_and_coverage(store: Store) -> None:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    rows = [
        {
            "ts": (now - timedelta(minutes=m)).isoformat(),
            "source": "SOLAR1",
            "speed": 400.0,
            "density": 1.0,
            "temperature": 1e5,
            "active": True,
            "quality": 0,
            "published_at": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
        }
        for m in [6, 7, 8, *range(20, 80)]  # 3 stored live, 60 recovered after a pause
    ]
    store.write([("solar_wind_plasma", row) for row in rows])

    for _ in range(50):  # writes become visible a moment after they are stored
        delay, coverage = space_weather_slos(store)
        if delay.met is not None:
            break
        time.sleep(0.1)
    assert delay.met is True
    seconds, rest = delay.value.split(" s over ")
    assert 25 <= int(seconds) <= 60
    assert rest == "3 live rows"
    assert delay.how.endswith("; 60 rows recovered after a pause not counted")
    assert coverage.value == "4.4% of 1-minute rows"  # 63 of 1,440
    assert coverage.met is False
