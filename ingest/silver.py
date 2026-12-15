"""Silver layer: parsed, deduplicated element sets partitioned by epoch date (FR-CAT2/CAT4).

Layout: `silver/gp_elements/epoch_date=YYYY-MM-DD/data.parquet` (Hive-style, readable by
DuckDB with `hive_partitioning`). An upsert rewrites only the partitions that new rows touch.
When the same element set (norad_id, epoch, element_set_no) arrives again, the stored row and
its first-seen `snapshot_ts` are kept.

Records the parser rejects are written to `silver/gp_quarantine/{group}/{snapshot_id}.parquet`
with the reason and the raw record, so nothing disappears silently.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import lakefs
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ingest.bronze import snapshot_id
from ingest.lake import get_object, put_object
from ingest.omm import SCHEMA, Rejected, deduplicate, load_omm_json, parse_omm
from ingest.sources import Fetched

SILVER_GP_PREFIX = "silver/gp_elements"
QUARANTINE_PREFIX = "silver/gp_quarantine"
PARQUET = "application/vnd.apache.parquet"

_QUARANTINE_FIELDS: list[pa.Field[Any]] = [
    pa.field("group", pa.string(), nullable=False),
    pa.field("snapshot_ts", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("stage", pa.string(), nullable=False),
    pa.field("record_index", pa.int64(), nullable=False),
    pa.field("norad_id", pa.string()),
    pa.field("reason", pa.string(), nullable=False),
    pa.field("raw", pa.string()),
]
QUARANTINE_SCHEMA = pa.schema(_QUARANTINE_FIELDS)


@dataclass(frozen=True)
class ParsedSnapshot:
    group: str
    elements: pa.Table
    quarantine: pa.Table


@dataclass(frozen=True)
class SilverWrite:
    partitions: list[str]
    rows_in: int
    rows_added: int


def partition_path(epoch_date: date) -> str:
    return f"{SILVER_GP_PREFIX}/epoch_date={epoch_date.isoformat()}/data.parquet"


def quarantine_path(group: str, fetched: Fetched) -> str:
    return f"{QUARANTINE_PREFIX}/{group}/{snapshot_id(fetched.fetched_at)}.parquet"


def to_parquet(table: pa.Table) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    return buffer.getvalue()


def from_parquet(data: bytes, schema: pa.Schema) -> pa.Table:
    return pq.read_table(io.BytesIO(data), schema=schema)


def parse_snapshot(fetched: Fetched, source: str = "celestrak") -> ParsedSnapshot:
    """Parse one bronze download into element rows plus quarantine rows."""
    try:
        records = load_omm_json(fetched.body)
    except ValueError as exc:  # includes TleInputError and JSON decode errors
        rejected = [Rejected(index=-1, norad_id=None, reason=f"payload: {exc}")]
        return ParsedSnapshot(
            fetched.group,
            SCHEMA.empty_table(),
            quarantine_table(fetched, rejected, records=[]),
        )

    result = parse_omm(records, source=source, snapshot_ts=fetched.fetched_at)
    return ParsedSnapshot(
        fetched.group,
        result.table,
        quarantine_table(fetched, result.rejected, records=records),
    )


def split_by_epoch_date(table: pa.Table) -> dict[date, pa.Table]:
    """Split element rows into per-UTC-day partitions."""
    if table.num_rows == 0:
        return {}
    day_array = pc.cast(table.column("epoch"), pa.date32())
    days = sorted({day for day in day_array.to_pylist() if day is not None})
    return {day: table.filter(pc.equal(day_array, pa.scalar(day, pa.date32()))) for day in days}


def merge_partition(existing: pa.Table | None, new: pa.Table) -> pa.Table:
    """Existing rows first, then new; dedup keeps the highest element set, earliest seen."""
    combined = new if existing is None else pa.concat_tables([existing, new])
    return deduplicate(combined)


def upsert_elements(branch: lakefs.Branch, new: pa.Table) -> SilverWrite:
    """Merge `new` into the epoch-date partitions it touches on `branch`."""
    partitions: list[str] = []
    rows_added = 0
    for day, rows in split_by_epoch_date(new).items():
        path = partition_path(day)
        existing = (
            from_parquet(get_object(branch, path), SCHEMA) if branch.object(path).exists() else None
        )
        merged = merge_partition(existing, rows)
        rows_added += merged.num_rows - (existing.num_rows if existing is not None else 0)
        put_object(branch, path, to_parquet(merged), PARQUET)
        partitions.append(path)
    return SilverWrite(partitions=partitions, rows_in=new.num_rows, rows_added=rows_added)


def write_quarantine(branch: lakefs.Branch, fetched: Fetched, quarantine: pa.Table) -> str | None:
    if quarantine.num_rows == 0:
        return None
    path = quarantine_path(fetched.group, fetched)
    put_object(branch, path, to_parquet(quarantine), PARQUET)
    return path


def quarantine_table(
    fetched: Fetched, rejected: list[Rejected], records: list[dict[str, Any]]
) -> pa.Table:
    """Rejected records as quarantine rows, each with its reason and raw JSON."""
    rows = [
        {
            "group": fetched.group,
            "snapshot_ts": fetched.fetched_at,
            "stage": "parse",
            "record_index": r.index,
            "norad_id": None if r.norad_id is None else str(r.norad_id),
            "reason": r.reason,
            "raw": json.dumps(records[r.index], default=str) if r.index >= 0 else None,
        }
        for r in rejected
    ]
    return pa.Table.from_pylist(rows, schema=QUARANTINE_SCHEMA)
