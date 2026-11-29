"""Physics validators for element sets (PRD §7.1, DQ-03 to DQ-07).

Orbits obey physics, so these checks catch corrupt data that a schema check cannot. All checks
are vectorised over a silver element table (`ingest.omm.SCHEMA`) and split it into:

- `valid`: rows that describe a possible orbit, with derived geometry and flag columns added;
- `rejected`: rows that cannot be an orbit, with the failed check and the reason.

Rules:

- DQ-03 (reject): all numeric elements finite; 0 <= eccentricity < 1; 0 <= inclination <= 180;
  mean motion > 0.
- DQ-05 (reject): Kepler's third law gives the semi-major axis from mean motion; the perigee
  radius a(1 - e) must lie outside the Earth. CelesTrak OMM carries no separate semi-major axis
  or period to compare against, so this is the physical form of the consistency check.
- DQ-04 (flag `reentering`): perigee altitude below 100 km.
- DQ-06 (flag `stale`): element age above 30 days. Until SATCAT is ingested this applies to
  every object, not only active payloads; `future_epoch` flags epochs more than a day ahead.
- DQ-07 (flag `bstar_out_of_range`): |B*| above 0.5 per Earth radius.

Geometry uses the WGS-72 constants that SGP4 itself uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from ingest.omm import SCHEMA

MU_KM3_S2 = 398_600.8  # WGS-72
EARTH_RADIUS_KM = 6_378.135  # WGS-72
SECONDS_PER_DAY = 86_400.0
MINUTES_PER_DAY = 1_440.0

REENTRY_PERIGEE_KM = 100.0
STALE_AFTER_HOURS = 30 * 24.0
FUTURE_EPOCH_HOURS = 24.0
BSTAR_LIMIT = 0.5
LEO_MAX_PERIGEE_KM = 2_000.0
HEO_MIN_ECCENTRICITY = 0.25
GEO_PERIOD_MIN = (1_400.0, 1_480.0)
MAX_INCLINATION_DEG = 180.0

NUMERIC_ELEMENTS = (
    "mean_motion",
    "eccentricity",
    "inclination",
    "raan",
    "arg_perigee",
    "mean_anomaly",
    "bstar",
    "mean_motion_dot",
    "mean_motion_ddot",
)

_DERIVED_FIELDS: list[pa.Field[Any]] = [
    pa.field("semi_major_axis_km", pa.float64(), nullable=False),
    pa.field("perigee_km", pa.float64(), nullable=False),
    pa.field("apogee_km", pa.float64(), nullable=False),
    pa.field("period_min", pa.float64(), nullable=False),
    pa.field("regime", pa.string(), nullable=False),
    pa.field("element_age_h", pa.float64(), nullable=False),
    pa.field("reentering", pa.bool_(), nullable=False),
    pa.field("stale", pa.bool_(), nullable=False),
    pa.field("future_epoch", pa.bool_(), nullable=False),
    pa.field("bstar_out_of_range", pa.bool_(), nullable=False),
]
VALIDATED_SCHEMA = pa.schema([*SCHEMA, *_DERIVED_FIELDS])

_REJECTED_FIELDS: list[pa.Field[Any]] = [
    pa.field("norad_id", pa.int64(), nullable=False),
    pa.field("epoch", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("element_set_no", pa.int64(), nullable=False),
    pa.field("snapshot_ts", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("check", pa.string(), nullable=False),
    pa.field("reason", pa.string(), nullable=False),
]
REJECTED_SCHEMA = pa.schema(_REJECTED_FIELDS)

FloatArray = npt.NDArray[np.float64]
BoolArray = npt.NDArray[np.bool_]


@dataclass(frozen=True)
class PhysicsResult:
    valid: pa.Table
    rejected: pa.Table


def semi_major_axis_km(mean_motion_rev_day: FloatArray) -> FloatArray:
    """Kepler's third law: a = (mu / n^2)^(1/3), n in rad/s."""
    n_rad_s = mean_motion_rev_day * 2.0 * np.pi / SECONDS_PER_DAY
    with np.errstate(divide="ignore", invalid="ignore"):
        result: FloatArray = np.cbrt(MU_KM3_S2 / n_rad_s**2)
    return result


def classify_regime(
    perigee_km: FloatArray, eccentricity: FloatArray, period_min: FloatArray
) -> list[str]:
    regimes = np.full(perigee_km.shape, "MEO", dtype=object)
    geo = (period_min >= GEO_PERIOD_MIN[0]) & (period_min <= GEO_PERIOD_MIN[1])
    regimes[geo] = "GEO"
    regimes[perigee_km < LEO_MAX_PERIGEE_KM] = "LEO"
    regimes[eccentricity >= HEO_MIN_ECCENTRICITY] = "HEO"
    return [str(r) for r in regimes]


def validate_physics(table: pa.Table, now: datetime) -> PhysicsResult:
    """Split `table` into physically valid rows (with derived columns) and rejected rows."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    columns = {name: _floats(table, name) for name in NUMERIC_ELEMENTS}
    n = columns["mean_motion"]
    e = columns["eccentricity"]
    inc = columns["inclination"]

    reasons: list[list[str]] = [[] for _ in range(table.num_rows)]
    checks: list[str | None] = [None] * table.num_rows

    def fail(mask: BoolArray, check: str, message: str) -> None:
        for index in np.flatnonzero(mask):
            reasons[index].append(message)
            checks[index] = checks[index] or check

    finite = np.logical_and.reduce([np.isfinite(values) for values in columns.values()])
    fail(~finite, "DQ-03", "non-finite element value")
    with np.errstate(invalid="ignore"):
        fail(finite & ((e < 0) | (e >= 1)), "DQ-03", "eccentricity outside [0, 1)")
        fail(
            finite & ((inc < 0) | (inc > MAX_INCLINATION_DEG)),
            "DQ-03",
            "inclination outside [0, 180]",
        )
        fail(finite & (n <= 0), "DQ-03", "mean motion not positive")

    plausible = np.array([not r for r in reasons], dtype=bool)
    a = np.where(plausible, semi_major_axis_km(np.where(plausible, n, 1.0)), np.nan)
    perigee_radius = a * (1.0 - e)
    fail(plausible & (perigee_radius <= EARTH_RADIUS_KM), "DQ-05", "perigee inside the Earth")

    keep = np.array([not r for r in reasons], dtype=bool)
    rejected = _rejected_table(table, ~keep, checks, reasons)
    if not keep.any():
        return PhysicsResult(VALIDATED_SCHEMA.empty_table(), rejected)

    kept = table.filter(pa.array(keep))
    a_k, e_k, n_k = a[keep], e[keep], n[keep]
    perigee = a_k * (1.0 - e_k) - EARTH_RADIUS_KM
    apogee = a_k * (1.0 + e_k) - EARTH_RADIUS_KM
    period = MINUTES_PER_DAY / n_k
    epoch_us = kept.column("epoch").cast(pa.int64()).to_numpy()
    age_h = (int(now.timestamp() * 1_000_000) - epoch_us) / 3.6e9

    derived = {
        "semi_major_axis_km": a_k,
        "perigee_km": perigee,
        "apogee_km": apogee,
        "period_min": period,
        "regime": classify_regime(perigee, e_k, period),
        "element_age_h": age_h,
        "reentering": perigee < REENTRY_PERIGEE_KM,
        "stale": age_h > STALE_AFTER_HOURS,
        "future_epoch": age_h < -FUTURE_EPOCH_HOURS,
        "bstar_out_of_range": np.abs(columns["bstar"][keep]) > BSTAR_LIMIT,
    }
    valid = kept
    for field in _DERIVED_FIELDS:
        valid = valid.append_column(field, pa.array(derived[field.name], type=field.type))
    return PhysicsResult(valid, rejected)


def _floats(table: pa.Table, name: str) -> FloatArray:
    values: FloatArray = table.column(name).to_numpy().astype(np.float64)
    return values


def _rejected_table(
    table: pa.Table, mask: BoolArray, checks: list[str | None], reasons: list[list[str]]
) -> pa.Table:
    indices = np.flatnonzero(mask)
    if len(indices) == 0:
        return REJECTED_SCHEMA.empty_table()
    base = table.take(indices).select(["norad_id", "epoch", "element_set_no", "snapshot_ts"])
    base = base.append_column("check", pa.array([checks[i] or "" for i in indices]))
    base = base.append_column("reason", pa.array(["; ".join(reasons[i]) for i in indices]))
    return base.cast(REJECTED_SCHEMA)
