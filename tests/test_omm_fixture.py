"""OMM parsing on a real CelesTrak download (see tests/fixtures/celestrak/README.md).

The fixture is the `last-30-days` group: recent launches, so it exercises 6-digit catalog
numbers with real data rather than hand-written records.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pyarrow.compute as pc

from ingest.omm import SCHEMA, count_six_digit, deduplicate, load_omm_json, parse_omm

FIXTURE = Path(__file__).parent / "fixtures" / "celestrak" / "last-30-days.json"
SNAPSHOT = datetime(2026, 11, 29, tzinfo=UTC)


def test_real_celestrak_payload_parses_completely() -> None:
    records = load_omm_json(FIXTURE.read_bytes())

    result = parse_omm(records, source="celestrak", snapshot_ts=SNAPSHOT)

    assert result.rejected == []
    assert result.table.num_rows == len(records) > 0
    assert result.table.schema == SCHEMA


def test_real_payload_contains_six_digit_objects() -> None:
    table = parse_omm(
        load_omm_json(FIXTURE.read_bytes()), source="celestrak", snapshot_ts=SNAPSHOT
    ).table

    assert count_six_digit(table) > 0
    assert pc.min(table.column("norad_id")).as_py() > 0


def test_deduplicate_keeps_one_row_per_object_and_epoch() -> None:
    table = parse_omm(
        load_omm_json(FIXTURE.read_bytes()), source="celestrak", snapshot_ts=SNAPSHOT
    ).table
    keys = {
        (row["norad_id"], row["epoch"]) for row in table.select(["norad_id", "epoch"]).to_pylist()
    }

    assert deduplicate(table).num_rows == len(keys)
