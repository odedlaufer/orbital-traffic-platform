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
from datetime import date, datetime
from typing import Any

import pyarrow as pa
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ingest.omm import ParseResult, Rejected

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
    """Parse a SATCAT CSV download; header must contain the required columns."""
    if snapshot_ts.tzinfo is None:
        raise ValueError("snapshot_ts must be timezone-aware")
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
    missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"not a SATCAT CSV: missing columns {missing}")

    rows: list[dict[str, Any]] = []
    rejected: list[Rejected] = []
    for index, raw in enumerate(reader):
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
