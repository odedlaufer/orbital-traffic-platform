"""A SOCRATES report compared with element sets from the lake, and the result on main."""

from __future__ import annotations

import io
from pathlib import Path

import lakefs
import pyarrow.parquet as pq
import pytest

from ingest.lake import get_object
from tests.integration.test_population_publish import T0, publish_catalog
from tests.test_screening import START
from tests.test_socrates import CATALOG, line, report
from validation.socrates import compare, parse_report, publish, read_elements

pytestmark = pytest.mark.integration


def test_comparison_is_merged(repo: lakefs.Repository, tmp_path: Path) -> None:
    publish_catalog(repo, tmp_path, T0, 1, 2, 3)
    main = repo.branch("main")
    commit_id = main.head.get_commit().id
    elements = read_elements(repo.ref(commit_id), T0)
    events = parse_report(report(line(1, 2, START, 1.0), line(1, 700, START, 2.0)))

    for _ in range(2):  # comparing the same report again replaces the result
        commit_id = main.head.get_commit().id
        comparison = compare(events, T0, elements, CATALOG, hours=1, workers=1)
        merged = publish(repo, commit_id, T0, comparison)
        assert merged == main.head.get_commit().id

    [path] = [o.path for o in main.objects(prefix="gold/validation/")]
    rows = pq.read_table(io.BytesIO(get_object(main, path)), partitioning=None).to_pylist()
    assert len(rows) == 2
    assert rows[1]["outcome"] == "object not in our catalog"
    [path] = [o.path for o in main.objects(prefix="gold/validation_summary/")]
    [summary] = pq.read_table(io.BytesIO(get_object(main, path)), partitioning=None).to_pylist()
    assert (summary["events"], summary["source_commit"]) == (2, commit_id)
