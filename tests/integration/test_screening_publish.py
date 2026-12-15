"""Screening results from a merged catalog to merged gold tables, through the checks."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path
from typing import Any

import lakefs
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from analytics.population import read_inputs
from ingest.lake import get_object
from screening.engine import CONJUNCTION_SCHEMA, Settings
from screening.pairs import label_pairs
from screening.parallel import screen
from screening.publish import publish, screened_before, table_path
from screening.run import select_objects
from tests.integration.test_population_publish import T0, publish_catalog, publish_satcat

pytestmark = pytest.mark.integration


def rows(ref: lakefs.Reference, path: str) -> list[dict[str, Any]]:
    table: list[dict[str, Any]] = pq.read_table(
        io.BytesIO(get_object(ref, path)), partitioning=None
    ).to_pylist()
    return table


def test_results_are_merged_only_when_they_pass(repo: lakefs.Repository, tmp_path: Path) -> None:
    publish_catalog(repo, tmp_path, T0, 25544, 31141, 100123)
    publish_satcat(repo, tmp_path)
    main = repo.branch("main")
    source = main.head.get_commit().id
    inputs = read_inputs(repo.ref(source), source)
    settings = Settings(inputs.taken_at, hours=2)
    result = screen(select_objects(inputs), settings, workers=1)
    result = replace(result, conjunctions=label_pairs(result.conjunctions, inputs.satcat))

    assert not screened_before(repo.ref(source), inputs)
    published = publish(repo, inputs, settings, result, now=T0)

    assert screened_before(main, inputs)
    assert published.run_id == "screen-20261215T080100Z"
    assert published.merge_commit == main.head.get_commit().id
    assert {b.id for b in repo.branches(prefix="screen-")} == set()
    [run] = rows(main, table_path("screening_runs", inputs))
    assert (run["objects"], run["source_commit"], run["hours"]) == (3, source, 2.0)
    assert len(rows(main, table_path("conjunctions", inputs))) == run["approaches"]
    assert main.object("_reports/screening/screen-20261215T080100Z.json").exists()

    # The same result presented for a catalog without those objects must not reach main.
    only_one = replace(inputs, elements=inputs.elements.slice(0, 1))
    approach = {
        "primary_id": 31141,
        "secondary_id": 100123,
        "tca": T0,
        "miss_km": 1.0,
        "rel_speed_kms": 10.0,
        "primary_age_h": 1.0,
        "secondary_age_h": 1.0,
    }
    found = pa.Table.from_pylist([approach], schema=CONJUNCTION_SCHEMA)
    wrong = replace(result, conjunctions=label_pairs(found, inputs.satcat))
    blocked = publish(repo, only_one, settings, wrong, now=T0.replace(hour=9))

    assert blocked.merge_commit is None
    assert [r.check for r in blocked.report.blocking_failures] == ["DQ-10"]
    assert main.head.get_commit().id == published.merge_commit
    assert {b.id for b in repo.branches(prefix="screen-")} == {blocked.run_id}
