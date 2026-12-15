"""Downloaded GP history through write-audit-publish, next to the live catalog."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import lakefs
import pytest

from ingest.history import HistoryStore
from ingest.history_lake import SILVER_HISTORY_PREFIX
from ingest.lake import get_object
from ingest.omm import SCHEMA
from ingest.run import RunStatus, ingest_history
from ingest.silver import SILVER_GP_PREFIX, from_parquet
from ingest.sources import Fetched
from ingest.spacetrack import HistoryQuery
from tests.factories import omm_record
from validate.events import CatalogMerged, Emitted
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
FIRST = (date(2024, 12, 1), date(2025, 6, 1))
SECOND = (date(2025, 6, 1), date(2025, 12, 1))


def record(norad_id: int, epoch: str, **overrides: Any) -> dict[str, Any]:
    values = omm_record(NORAD_CAT_ID=norad_id, EPOCH=epoch, **overrides)
    return {key: str(value) for key, value in values.items()}


def save(
    store: HistoryStore, dates: tuple[date, date], minute: int, *records: dict[str, Any]
) -> Path:
    body = json.dumps(records).encode()
    fetched = Fetched("h", "https://st.test/q", body, T0 + timedelta(minutes=minute), None, None)
    return store.save(HistoryQuery((1, 2), *dates), fetched, len(records))


def silver(repo: lakefs.Repository) -> dict[str, list[dict[str, Any]]]:
    main = repo.branch("main")
    return {
        item.path.split("/")[2]: from_parquet(get_object(main, item.path), SCHEMA).to_pylist()
        for item in main.objects(prefix=f"{SILVER_HISTORY_PREFIX}/")
    }


def never(event: CatalogMerged) -> Emitted:
    raise AssertionError(f"a history merge must not trigger screening: {event}")


def test_history_is_loaded_once_and_merged_without_an_event(
    repo: lakefs.Repository, tmp_path: Path
) -> None:
    store = HistoryStore(tmp_path)
    raw = save(
        store,
        FIRST,
        0,
        record(1, "2024-12-31T23:00:00", MEAN_MOTION=15.1, CREATION_DATE="2025-01-01T01:00:00"),
        record(1, "2024-12-31T23:00:00", MEAN_MOTION=15.2, CREATION_DATE="2025-01-02T01:00:00"),
        record(1, "2025-01-01T01:00:00"),
        record(2, "2025-01-01T01:00:00", ECCENTRICITY=1.2),
    )

    run = ingest_history(store=store, repo=repo, now=lambda: T0)
    assert run.branch == "ingest-history-20261215T090000Z"
    result = audit_and_publish(repo, run.branch, now=T0, notify=never)

    assert result.merged, result.blocked_reason
    assert result.event is None
    assert result.physics.rejected == 1
    assert set(result.physics.flags.values()) == {0}, "history must not be flagged as stale"
    assert [(r.check, r.passed) for r in result.report.results] == [
        ("DQ-03/05", False),
        ("DQ-01", True),
        ("DQ-08", True),
        ("DQ-02", True),
    ]
    months = silver(repo)
    assert {month: len(rows) for month, rows in months.items()} == {
        "epoch_month=2024-12": 1,
        "epoch_month=2025-01": 1,
    }
    assert months["epoch_month=2024-12"][0]["mean_motion"] == 15.2, "latest publication wins"
    main = repo.branch("main")
    bronze = "bronze/gp_history/2024-12-01_2025-06-01/20261215T090000Z.json"
    assert get_object(main, bronze) == raw.read_bytes()
    assert not list(main.objects(prefix=f"{SILVER_GP_PREFIX}/"))
    assert raw.exists(), "the local copy is kept"

    again = ingest_history(store=store, repo=repo, now=lambda: T0 + timedelta(hours=1))
    assert again.status is RunStatus.NOTHING_NEW


def test_later_downloads_are_added(repo: lakefs.Repository, tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    boundary = "2025-06-01T00:00:00"  # returned by both ranges
    save(store, FIRST, 0, record(1, boundary))
    first = ingest_history(store=store, repo=repo, now=lambda: T0)
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=T0).merged

    save(store, SECOND, 1, record(1, boundary), record(2, "2025-06-02T00:00:00"))
    later = T0 + timedelta(hours=1)
    second = ingest_history(store=store, repo=repo, now=lambda: later)
    assert second.branch is not None
    assert len(second.written) == 1
    assert audit_and_publish(repo, second.branch, now=later).merged

    assert {month: len(rows) for month, rows in silver(repo).items()} == {"epoch_month=2025-06": 2}


def test_file_changed_on_disk_is_refused(repo: lakefs.Repository, tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    save(store, FIRST, 0, record(1, "2025-01-01T00:00:00")).write_bytes(b"[]")

    with pytest.raises(ValueError, match="SHA-256"):
        ingest_history(store=store, repo=repo, now=lambda: T0)


def test_foreign_objects_block_the_merge(repo: lakefs.Repository, tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    save(store, FIRST, 0, record(3, "2025-01-01T00:00:00"))

    run = ingest_history(store=store, repo=repo, now=lambda: T0)
    assert run.branch is not None
    result = audit_and_publish(repo, run.branch, now=T0)

    assert not result.merged
    assert [r.check for r in result.report.blocking_failures] == ["DQ-01"]
    assert silver(repo) == {}
