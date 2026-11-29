"""Unit tests for the catalog.merged event payload and stream config."""

from __future__ import annotations

import json

import pytest
from nats.js.api import StorageType

from validate.events import CatalogMerged, NatsSettings, stream_config

EVENT = CatalogMerged(
    run_id="ingest-celestrak-20261129T093814Z",
    repository="orbits",
    branch="ingest-celestrak-20261129T093814Z",
    merge_commit="fe1fc560",
    merged_at="2026-11-29T10:00:00+00:00",
    checks="4 checks, 0 blocking failures, 0 warnings",
    report="_reports/validation/ingest-celestrak-20261129T093814Z.json",
)


def test_message_id_is_stable_per_run() -> None:
    assert EVENT.msg_id == "catalog.merged:ingest-celestrak-20261129T093814Z"


def test_json_round_trip() -> None:
    assert CatalogMerged.from_json(EVENT.to_json()) == EVENT
    assert json.loads(EVENT.to_json())["merge_commit"] == "fe1fc560"


def test_stream_is_durable_and_deduplicates() -> None:
    config = stream_config()

    assert config.name == "CATALOG"
    assert config.subjects == ["catalog.>"]
    assert config.storage is StorageType.FILE
    assert config.duplicate_window == 24 * 3600.0


def test_default_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NATS_URL", raising=False)

    assert NatsSettings(_env_file=None).url == "nats://127.0.0.1:4222"
