"""Loads the downloaded GP history into bronze and silver on an ingest branch (FR-CAT7, ADR-0007).

- Bronze: `bronze/gp_history/{start}_{end}/{snapshot_id}.json`, byte for byte, with the query
  (objects and range) in the object's metadata.
- Silver: `silver/gp_history/epoch_month=YYYY-MM/data.parquet`, same columns as
  `silver/gp_elements`. It is a separate table because the live catalog rewrites its recent
  partitions every two hours and a backfill must never conflict with it. Both hold the sampled
  objects for the last days of the window, so readers that combine them deduplicate on
  (norad_id, epoch).

When Space-Track published several versions of one element set, the latest one is kept.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import lakefs
import numpy as np
import pyarrow as pa

from ingest.bronze import JSON, BronzeWrite, bronze_metadata, sha256_hex
from ingest.history import HistoryFile
from ingest.lake import get_object, put_object
from ingest.omm import SCHEMA, deduplicate, load_omm_json, parse_omm
from ingest.silver import (
    PARQUET,
    SilverWrite,
    from_parquet,
    merge_partition,
    quarantine_table,
    to_parquet,
    write_quarantine,
)
from ingest.sources import Fetched

BRONZE_HISTORY_PREFIX = "bronze/gp_history"
SILVER_HISTORY_PREFIX = "silver/gp_history"
HISTORY_GROUP = "gp-history"


@dataclass(frozen=True)
class HistoryWrite:
    bronze: list[BronzeWrite]
    silver: SilverWrite
    downloaded_rows: int
    quarantined_rows: int
    quarantine_paths: list[str]


def bronze_history_path(file: HistoryFile) -> str:
    return f"{BRONZE_HISTORY_PREFIX}/{file.start}_{file.end}/{file.path.name}"


def not_in_lake(files: Sequence[HistoryFile], ref: lakefs.Reference) -> list[HistoryFile]:
    """Downloaded files whose bronze object is not at `ref` yet."""
    loaded = {item.path for item in ref.objects(prefix=f"{BRONZE_HISTORY_PREFIX}/")}
    return [file for file in files if bronze_history_path(file) not in loaded]


def write_history(branch: lakefs.Branch, files: Sequence[HistoryFile], run_id: str) -> HistoryWrite:
    """Write `files` to bronze and merge their element sets into the monthly silver partitions."""
    bronze: list[BronzeWrite] = []
    tables: list[pa.Table] = [SCHEMA.empty_table()]
    quarantine_paths: list[str] = []
    downloaded = quarantined = 0
    for file in files:
        body = file.path.read_bytes()
        if sha256_hex(body) != file.sha256:
            raise ValueError(f"{file.path} does not match its SHA-256; it was changed on disk")
        fetched = Fetched(HISTORY_GROUP, file.url, body, file.fetched_at, None, None)

        path = bronze_history_path(file)
        metadata = bronze_metadata(fetched, run_id, "spacetrack") | {
            "norad_ids": ",".join(str(i) for i in file.norad_ids),
            "epoch_start": file.start.isoformat(),
            "epoch_end": file.end.isoformat(),
        }
        put_object(branch, path, body, JSON, metadata=metadata)
        bronze.append(BronzeWrite(HISTORY_GROUP, path, file.sha256, len(body)))

        # Latest publication first: deduplication keeps the first of equal element sets.
        records = load_omm_json(body)
        records.sort(key=lambda r: str(r.get("CREATION_DATE") or ""), reverse=True)
        parsed = parse_omm(records, source="spacetrack", snapshot_ts=file.fetched_at)
        tables.append(parsed.table)
        downloaded += len(records)
        rejected = quarantine_table(fetched, parsed.rejected, records)
        if (quarantine := write_quarantine(branch, fetched, rejected)) is not None:
            quarantine_paths.append(quarantine)
            quarantined += rejected.num_rows

    silver = upsert_history(branch, deduplicate(pa.concat_tables(tables)))
    return HistoryWrite(bronze, silver, downloaded, quarantined, quarantine_paths)


def month_path(month: date) -> str:
    return f"{SILVER_HISTORY_PREFIX}/epoch_month={month:%Y-%m}/data.parquet"


def split_by_month(table: pa.Table) -> dict[date, pa.Table]:
    """Split element rows into UTC calendar months, keyed by the first day."""
    if table.num_rows == 0:
        return {}
    epoch_us = table.column("epoch").cast(pa.int64()).to_numpy()
    months = epoch_us.astype("datetime64[us]").astype("datetime64[M]")
    return {
        date.fromisoformat(f"{month}-01"): table.filter(pa.array(months == month))
        for month in np.unique(months)
    }


def upsert_history(branch: lakefs.Branch, new: pa.Table) -> SilverWrite:
    """Merge `new` into the monthly partitions it touches on `branch`."""
    partitions: list[str] = []
    added = 0
    for month, rows in split_by_month(new).items():
        path = month_path(month)
        existing = (
            from_parquet(get_object(branch, path), SCHEMA) if branch.object(path).exists() else None
        )
        merged = merge_partition(existing, rows)
        added += merged.num_rows - (existing.num_rows if existing is not None else 0)
        put_object(branch, path, to_parquet(merged), PARQUET)
        partitions.append(path)
    return SilverWrite(partitions=partitions, rows_in=new.num_rows, rows_added=added)
