"""CelesTrak SATCAT CSV parsing into a typed Arrow table (FR-CAT5).

One row per cataloged object, 6-digit safe. Blank numeric and date fields become nulls; rows that
fail validation are returned as `Rejected` with the reason instead of failing the whole file.

Operational status codes (CelesTrak): `+` operational, `-` nonoperational, `P` partially
operational, `B` backup/standby, `S` spare, `X` extended mission, `D` decayed, `?` unknown.
"Active" means one of `+ P B S X`.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import lakefs
import pyarrow as pa
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ingest.bronze import snapshot_id
from ingest.lake import get_object, put_object
from ingest.omm import ParseResult, Rejected
from ingest.silver import PARQUET, QUARANTINE_SCHEMA, from_parquet, to_parquet
from ingest.sources import Fetched

SILVER_SATCAT_PATH = "silver/satcat/data.parquet"
SATCAT_QUARANTINE_PREFIX = "silver/satcat_quarantine"

ACTIVE_STATUS_CODES = frozenset({"+", "P", "B", "S", "X"})
OBJECT_TYPES = frozenset({"PAY", "R/B", "DEB", "UNK"})
REQUIRED_COLUMNS = ("OBJECT_NAME", "OBJECT_ID", "NORAD_CAT_ID", "OBJECT_TYPE", "LAUNCH_DATE")

_FIELDS: list[pa.Field[Any]] = [
    pa.field("norad_id", pa.int64(), nullable=False),
    pa.field("object_name", pa.string()),
    pa.field("intl_designator", pa.string()),
    pa.field("object_type", pa.string(), nullable=False),
    pa.field("ops_status_code", pa.string()),
    pa.field("owner", pa.string()),
    pa.field("launch_date", pa.date32()),
    pa.field("launch_site", pa.string()),
    pa.field("decay_date", pa.date32()),
    pa.field("period_min", pa.float64()),
    pa.field("inclination", pa.float64()),
    pa.field("apogee_km", pa.float64()),
    pa.field("perigee_km", pa.float64()),
    pa.field("rcs_m2", pa.float64()),
    pa.field("data_status_code", pa.string()),
    pa.field("orbit_center", pa.string()),
    pa.field("orbit_type", pa.string()),
    pa.field("snapshot_ts", pa.timestamp("us", tz="UTC"), nullable=False),
]
SATCAT_SCHEMA = pa.schema(_FIELDS)


class SatcatRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    norad_id: int = Field(alias="NORAD_CAT_ID", gt=0)
    object_name: str | None = Field(default=None, alias="OBJECT_NAME")
    intl_designator: str | None = Field(default=None, alias="OBJECT_ID")
    object_type: str = Field(alias="OBJECT_TYPE")
    ops_status_code: str | None = Field(default=None, alias="OPS_STATUS_CODE")
    owner: str | None = Field(default=None, alias="OWNER")
    launch_date: date | None = Field(default=None, alias="LAUNCH_DATE")
    launch_site: str | None = Field(default=None, alias="LAUNCH_SITE")
    decay_date: date | None = Field(default=None, alias="DECAY_DATE")
    period_min: float | None = Field(default=None, alias="PERIOD")
    inclination: float | None = Field(default=None, alias="INCLINATION")
    apogee_km: float | None = Field(default=None, alias="APOGEE")
    perigee_km: float | None = Field(default=None, alias="PERIGEE")
    rcs_m2: float | None = Field(default=None, alias="RCS")
    data_status_code: str | None = Field(default=None, alias="DATA_STATUS_CODE")
    orbit_center: str | None = Field(default=None, alias="ORBIT_CENTER")
    orbit_type: str | None = Field(default=None, alias="ORBIT_TYPE")

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_null(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("object_type")
    @classmethod
    def _known_type(cls, value: str) -> str:
        if value not in OBJECT_TYPES:
            raise ValueError(f"unknown object type {value!r}")
        return value


def parse_satcat_csv(payload: bytes, *, snapshot_ts: datetime) -> ParseResult:
    """Parse a SATCAT CSV download; raises ValueError if the payload is not a SATCAT CSV."""
    if snapshot_ts.tzinfo is None:
        raise ValueError("snapshot_ts must be timezone-aware")
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
    try:
        missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
        raw_rows = list(reader)
    except csv.Error as exc:
        raise ValueError(f"not a SATCAT CSV: {exc}") from exc
    if missing:
        raise ValueError(f"not a SATCAT CSV: missing columns {missing}")

    rows: list[dict[str, Any]] = []
    rejected: list[Rejected] = []
    for index, raw in enumerate(raw_rows):
        try:
            record = SatcatRecord.model_validate(raw)
        except ValidationError as exc:
            reason = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
            )
            rejected.append(Rejected(index, raw.get("NORAD_CAT_ID"), reason))
            continue
        rows.append(record.model_dump() | {"snapshot_ts": snapshot_ts})
    return ParseResult(pa.Table.from_pylist(rows, schema=SATCAT_SCHEMA), rejected)


def is_active(ops_status_code: str | None) -> bool:
    return ops_status_code in ACTIVE_STATUS_CODES


@dataclass(frozen=True)
class SatcatWrite:
    path: str | None  # None: unreadable payload, silver left as it was
    rows: int
    previous_rows: int
    rejected: int
    quarantine_path: str | None


def write_satcat(branch: lakefs.Branch, fetched: Fetched) -> SatcatWrite:
    """Replace silver SATCAT with this download (lakeFS keeps every earlier version).

    Rows that fail parsing go to `silver/satcat_quarantine/{snapshot_id}.parquet` with the raw
    CSV row as JSON. A payload that is not a SATCAT CSV at all (an HTML error page) is quarantined
    as a whole and leaves silver unchanged; DQ-01 then blocks the merge.
    """
    previous = (
        from_parquet(get_object(branch, SILVER_SATCAT_PATH), SATCAT_SCHEMA).num_rows
        if branch.object(SILVER_SATCAT_PATH).exists()
        else 0
    )
    try:
        result = parse_satcat_csv(fetched.body, snapshot_ts=fetched.fetched_at)
    except ValueError as exc:
        rejected = [Rejected(index=-1, norad_id=None, reason=f"payload: {exc}")]
        path = _write_quarantine(branch, fetched, rejected, raw_rows=[])
        return SatcatWrite(None, 0, previous, len(rejected), path)
    put_object(branch, SILVER_SATCAT_PATH, to_parquet(result.table), PARQUET)

    quarantine: str | None = None
    if result.rejected:
        raw_rows = list(csv.DictReader(io.StringIO(fetched.body.decode("utf-8-sig"))))
        quarantine = _write_quarantine(branch, fetched, result.rejected, raw_rows)
    return SatcatWrite(
        SILVER_SATCAT_PATH, result.table.num_rows, previous, len(result.rejected), quarantine
    )


def _write_quarantine(
    branch: lakefs.Branch,
    fetched: Fetched,
    rejected: list[Rejected],
    raw_rows: list[dict[str, Any]],
) -> str:
    path = f"{SATCAT_QUARANTINE_PREFIX}/{snapshot_id(fetched.fetched_at)}.parquet"
    table = pa.Table.from_pylist(
        [
            {
                "group": fetched.group,
                "snapshot_ts": fetched.fetched_at,
                "stage": "parse",
                "record_index": r.index,
                "norad_id": None if r.norad_id is None else str(r.norad_id),
                "reason": r.reason,
                "raw": json.dumps(raw_rows[r.index]) if r.index >= 0 else None,
            }
            for r in rejected
        ],
        schema=QUARANTINE_SCHEMA,
    )
    put_object(branch, path, to_parquet(table), PARQUET)
    return path
