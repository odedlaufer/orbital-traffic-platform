"""OMM (Orbit Mean-Elements Message) parsing into a typed Arrow table.

Accepts the JSON form of OMM served by CelesTrak (numbers as numbers) and Space-Track (numbers
as strings). Catalog numbers are int64 so 6-digit IDs (>= 100000) are first-class (ADR-0002).
TLE input is rejected outright: this project never parses TLEs (FR-CAT3).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SIX_DIGIT_THRESHOLD = 100_000

_FIELDS: list[pa.Field[Any]] = [
    pa.field("norad_id", pa.int64(), nullable=False),
    pa.field("object_name", pa.string()),
    pa.field("intl_designator", pa.string()),
    pa.field("epoch", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("mean_motion", pa.float64(), nullable=False),
    pa.field("eccentricity", pa.float64(), nullable=False),
    pa.field("inclination", pa.float64(), nullable=False),
    pa.field("raan", pa.float64(), nullable=False),
    pa.field("arg_perigee", pa.float64(), nullable=False),
    pa.field("mean_anomaly", pa.float64(), nullable=False),
    pa.field("bstar", pa.float64(), nullable=False),
    pa.field("mean_motion_dot", pa.float64(), nullable=False),
    pa.field("mean_motion_ddot", pa.float64(), nullable=False),
    pa.field("element_set_no", pa.int64(), nullable=False),
    pa.field("rev_at_epoch", pa.int64()),
    pa.field("classification", pa.string()),
    pa.field("ephemeris_type", pa.int64()),
    pa.field("source", pa.string(), nullable=False),
    pa.field("snapshot_ts", pa.timestamp("us", tz="UTC"), nullable=False),
]
SCHEMA = pa.schema(_FIELDS)


class TleInputError(ValueError):
    """Raised when TLE text is passed where OMM JSON is expected."""


class OmmRecord(BaseModel):
    """One OMM element set, validated for types only (physics checks live in validate/)."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

    norad_id: int = Field(alias="NORAD_CAT_ID", gt=0)
    object_name: str | None = Field(default=None, alias="OBJECT_NAME")
    intl_designator: str | None = Field(default=None, alias="OBJECT_ID")
    epoch: datetime = Field(alias="EPOCH")
    mean_motion: float = Field(alias="MEAN_MOTION")
    eccentricity: float = Field(alias="ECCENTRICITY")
    inclination: float = Field(alias="INCLINATION")
    raan: float = Field(alias="RA_OF_ASC_NODE")
    arg_perigee: float = Field(alias="ARG_OF_PERICENTER")
    mean_anomaly: float = Field(alias="MEAN_ANOMALY")
    bstar: float = Field(alias="BSTAR")
    mean_motion_dot: float = Field(alias="MEAN_MOTION_DOT")
    mean_motion_ddot: float = Field(alias="MEAN_MOTION_DDOT")
    element_set_no: int = Field(alias="ELEMENT_SET_NO", ge=0)
    rev_at_epoch: int | None = Field(default=None, alias="REV_AT_EPOCH")
    classification: str | None = Field(default=None, alias="CLASSIFICATION_TYPE")
    ephemeris_type: int | None = Field(default=None, alias="EPHEMERIS_TYPE")

    @field_validator("epoch")
    @classmethod
    def _epoch_is_utc(cls, value: datetime) -> datetime:
        """OMM epochs are UTC; sources omit the offset, so attach it (and normalise others)."""
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


@dataclass(frozen=True)
class Rejected:
    """A record that could not be parsed, kept for the quarantine report."""

    index: int
    norad_id: Any
    reason: str


@dataclass(frozen=True)
class ParseResult:
    table: pa.Table
    rejected: list[Rejected] = field(default_factory=list)


def load_omm_json(payload: bytes | str) -> list[dict[str, Any]]:
    """Decode an OMM JSON array; fail loudly on TLE text or any non-array payload."""
    text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    if _looks_like_tle(text):
        raise TleInputError("TLE input is not supported; request FORMAT=json (OMM)")
    data = json.loads(text)
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("expected a JSON array of OMM objects")
    return data


def parse_omm(
    records: Iterable[Mapping[str, Any]],
    *,
    source: str,
    snapshot_ts: datetime,
) -> ParseResult:
    """Validate OMM records and build an Arrow table with SCHEMA; bad records are rejected."""
    if snapshot_ts.tzinfo is None:
        raise ValueError("snapshot_ts must be timezone-aware")

    rows: list[dict[str, Any]] = []
    rejected: list[Rejected] = []
    for index, raw in enumerate(records):
        try:
            record = OmmRecord.model_validate(raw)
        except ValidationError as exc:
            reason = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
            )
            rejected.append(Rejected(index, raw.get("NORAD_CAT_ID"), reason))
            continue
        rows.append(record.model_dump() | {"source": source, "snapshot_ts": snapshot_ts})

    table = pa.Table.from_pylist(rows, schema=SCHEMA)
    return ParseResult(table=table, rejected=rejected)


def deduplicate(table: pa.Table) -> pa.Table:
    """Keep one row per (norad_id, epoch): the highest element_set_no (FR-CAT4).

    Output is sorted by norad_id, epoch. Exact duplicates collapse to one row.
    """
    if table.num_rows == 0:
        return table
    order = pc.sort_indices(
        table,
        sort_keys=[
            ("norad_id", "ascending"),
            ("epoch", "ascending"),
            ("element_set_no", "descending"),
        ],
    )
    ordered = table.take(order)
    ids = ordered.column("norad_id").to_numpy()
    epochs = ordered.column("epoch").cast(pa.int64()).to_numpy()
    first = np.ones(ordered.num_rows, dtype=bool)
    first[1:] = (ids[1:] != ids[:-1]) | (epochs[1:] != epochs[:-1])
    return ordered.filter(pa.array(first))


def count_six_digit(table: pa.Table) -> int:
    """Objects whose catalog number a TLE cannot represent (FR-CAT6, DQ-09)."""
    ids = table.column("norad_id").to_numpy()
    return int(np.count_nonzero(ids >= SIX_DIGIT_THRESHOLD))


def _looks_like_tle(text: str) -> bool:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    if len(lines) < 2:  # noqa: PLR2004
        return False
    candidates = [line for line in lines[:3] if len(line) >= 69]  # noqa: PLR2004
    return any(line[:2] == "1 " for line in candidates) and any(
        line[:2] == "2 " for line in candidates
    )
