"""Storm impact and manoeuvres: from the history in lakeFS to merged gold tables."""

from __future__ import annotations

import io
from typing import Any

import lakefs
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from analytics.decay import run
from analytics.manoeuvres import run as find_manoeuvres
from analytics.population import AnalyticsError
from ingest.history_lake import split_by_month, upsert_history
from ingest.lake import get_object, put_object
from ingest.omm import SCHEMA
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import PARQUET, to_parquet
from spaceweather.store import Store
from tests.integration.test_population_publish import T0
from tests.integration.test_space_weather_stream import store  # noqa: F401  (fixture)
from tests.test_history import obj
from tests.test_storm_impact import STORMS, kp_values, sinking

pytestmark = pytest.mark.integration


@pytest.fixture
def filled(repo: lakefs.Repository) -> lakefs.Repository:
    """The history of six pieces of debris, and SATCAT, on main."""
    elements = pa.concat_tables([sinking(n, 450, 60, STORMS) for n in range(1, 7)])
    columns: list[Any] = []
    for field in SCHEMA:
        if field.name in elements.column_names:
            columns.append(elements.column(field.name).cast(field.type))
        elif pa.types.is_timestamp(field.type):
            columns.append(pa.array([T0] * elements.num_rows, field.type))
        elif pa.types.is_string(field.type):
            columns.append(pa.array(["x"] * elements.num_rows, field.type))
        else:
            columns.append(pa.array([0] * elements.num_rows, field.type))
    branch = repo.branch("fill").create(source_reference="main")
    history = pa.table(columns, schema=SCHEMA)
    assert len(split_by_month(history)) == 14
    upsert_history(branch, history)
    satcat = pa.Table.from_pylist(
        [obj(n, "DEB", object_type="DEB") for n in range(1, 7)], schema=SATCAT_SCHEMA
    )
    put_object(branch, SILVER_SATCAT_PATH, to_parquet(satcat), PARQUET)
    branch.commit(message="fill")
    branch.merge_into(repo.branch("main"))
    return repo


def test_tables_are_merged_once(filled: lakefs.Repository, store: Store) -> None:  # noqa: F811
    with pytest.raises(AnalyticsError, match="space-weather-history"):
        run(filled, store)
    stored = {"source": "GFZ", "definitive": True, "published_at": T0.isoformat()}
    store.write(
        ("kp_index", {"ts": v.ts.isoformat(), "kp": v.kp} | stored) for v in kp_values(*STORMS)
    )
    store.settle()

    first = run(filled, store)
    again = run(filled, store)

    main = filled.branch("main")
    assert first.merge_commit == main.head.get_commit().id
    assert again.merge_commit is None
    impact = pq.read_table(
        io.BytesIO(get_object(main, "gold/storm_impact/data.parquet")), partitioning=None
    ).to_pylist()
    [strong] = [row for row in impact if row["storm_level"] == "G3 or more"]
    assert strong["factor"] == pytest.approx(2.2, abs=0.1)
    assert {b.id for b in filled.branches(prefix="analytics-")} == set()


def test_manoeuvres_are_merged_once(filled: lakefs.Repository) -> None:
    first = find_manoeuvres(filled)
    again = find_manoeuvres(filled)

    assert first.merge_commit == filled.branch("main").head.get_commit().id
    assert again.merge_commit is None
    assert first.check.passed
    [debris] = first.tables["manoeuvre_quality"].to_pylist()
    assert (debris["object_group"], debris["objects"]) == ("debris", 6)
