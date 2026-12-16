"""Finds manoeuvres in the two-year orbit history (FR-AN2, DQ-13). ADR-0014 explains the method.

Between two element sets an object without an engine loses a little height, about as much as in the
days around it. A step that is much larger than that, larger than the noise of the object's own
orbits, and still there in the following element sets, is a manoeuvre.

The detector does not know what it looks at. Debris and rocket bodies cannot manoeuvre, so whatever
it finds there is a false alarm: their share measures how good it is.

Written to main: `gold/manoeuvres` (one row per manoeuvre) and `gold/manoeuvre_quality` (how often
each kind of object was flagged).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

import lakefs
import numpy as np
import numpy.typing as npt
import pyarrow as pa

from analytics.decay import read_history
from analytics.population import AnalyticsError
from analytics.publish import already_published, publish_tables
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH, is_active
from ingest.silver import from_parquet
from validate.checks import CheckResult, Severity
from validate.physics import EARTH_RADIUS_KM, semi_major_axis_km

type Floats = npt.NDArray[np.float64]
type Flags = npt.NDArray[np.bool_]

DAY = 86_400.0
MIN_SETS = 30
MAX_STEP_DAYS = 3.0
MIN_PERIGEE_KM = 300.0  # below, the last days of an object look like anything
MAX_ALTITUDE_KM = 2_000.0  # the sample is in LEO; anything higher is a confused object

# Altitude: loss of height by drag in km per day of a typical object, the median of the debris in
# the history sample (ADR-0014).
DRAG_KM_PER_DAY = {
    300: 6.0,
    400: 1.2,
    500: 0.3,
    600: 0.07,
    700: 0.015,
    800: 0.01,
    900: 0.005,
    1000: 0.002,
    1200: 0.001,
}
FASTEST = 2.5  # times its own typical drag: solar activity, storms, tumbling

NOISES = 6.0  # a step counts from this many times the noise of the object
MIN_STEP_KM = 0.03
MIN_TILT_DEG = 0.02
DRAG_MARGIN = 1.5  # storms make an object sink up to this much more than usual
RATE_WINDOW = 15  # steps
LASTING_SETS = 3
LASTING_SHARE = 0.5
SAME_EVENT_DAYS = 1.5

MAX_FALSE_SHARE = 0.01  # DQ-13
STATIONS = {25544: "ISS", 48274: "Tiangong"}
PASSIVE_GROUPS = ("debris", "rocket body")

RAISE, LOWER, PLANE = "raise", "lower", "plane change"


# ---------------------------------------------------------------- detection


@dataclass(frozen=True)
class Orbits:
    """Element sets of one object, oldest first."""

    seconds: Floats  # since 1970
    sma_km: Floats
    perigee_km: Floats
    inclination: Floats  # degrees


@dataclass(frozen=True)
class Manoeuvre:
    start: float  # last element set before it, seconds since 1970
    end: float  # first element set after it
    delta_a_km: float  # beyond what drag explains
    delta_i_deg: float
    kind: str


@dataclass(frozen=True)
class Detection:
    manoeuvres: list[Manoeuvre]
    steps: int  # pairs of consecutive element sets that were judged
    flagged: int


def typical_drag(altitude_km: Floats) -> Floats:
    """Loss of height by drag in km per day of a typical object."""
    result: Floats = np.exp(
        np.interp(altitude_km, list(DRAG_KM_PER_DAY), np.log(list(DRAG_KM_PER_DAY.values())))
    )
    return result


def _running_median(values: Floats, window: int) -> Floats:
    half = window // 2
    padded = np.pad(values, half, mode="edge")
    result: Floats = np.median(np.lib.stride_tricks.sliding_window_view(padded, window), axis=1)
    return result


def _noise(residual: Floats) -> float:
    return 1.4826 * float(np.median(np.abs(residual - np.median(residual))))


def _lasting(values: Floats, seconds: Floats, rate: Floats) -> Floats:
    """Step between the medians of the 3 sets before and after, without the usual drift."""
    count = len(values)
    result = np.zeros(count - 1)
    inner = np.arange(LASTING_SETS - 1, count - LASTING_SETS)
    if len(inner) == 0:
        return result

    def level(offsets: range) -> Floats:
        columns = np.array([inner + offset for offset in offsets])
        drift = rate[inner] * (seconds[columns] - seconds[inner]) / DAY
        middle: Floats = np.median(values[columns] - drift, axis=0)
        return middle

    result[inner] = level(range(1, LASTING_SETS + 1)) - level(range(1 - LASTING_SETS, 1))
    return result


def detect(orbits: Orbits) -> Detection:
    """Manoeuvres of one object, whatever it is."""
    if len(orbits.seconds) < MIN_SETS:
        return Detection([], 0, 0)
    days = np.diff(orbits.seconds) / DAY
    altitude = orbits.sma_km[:-1] - EARTH_RADIUS_KM
    judged = (
        (days <= MAX_STEP_DAYS)
        & (orbits.perigee_km[1:] >= MIN_PERIGEE_KM)
        & (altitude < MAX_ALTITUDE_KM)
    )

    step_a = np.diff(orbits.sma_km)
    typical = typical_drag(altitude)
    rate = _running_median(step_a / days, RATE_WINDOW)
    # How light the object is compared with a typical one. A satellite that holds its height counts
    # as typical, because it starts to sink like one as soon as it stops.
    lightness = max(1.0, float(np.median(-rate / typical)))
    usual = np.clip(rate, -FASTEST * lightness * typical, 0.0)
    extra_a = step_a - usual * days
    limit_a = np.maximum(MIN_STEP_KM, NOISES * _noise(extra_a)) + DRAG_MARGIN * -usual * days
    limit_a = np.where(extra_a < 0, limit_a + typical * days, limit_a)
    moved = _is_step(extra_a, _lasting(orbits.sma_km, orbits.seconds, usual), limit_a) & judged

    step_i = np.diff(orbits.inclination)
    drift_i = _running_median(step_i / days, RATE_WINDOW)
    extra_i = step_i - drift_i * days
    limit_i = np.full(len(step_i), max(MIN_TILT_DEG, NOISES * _noise(extra_i)))
    lasting_i = _lasting(orbits.inclination, orbits.seconds, drift_i)
    tilted = _is_step(extra_i, lasting_i, limit_i) & judged

    # The larger of the two, each in units of its own limit, gives the kind.
    plane = tilted & (np.abs(extra_i) / limit_i > np.abs(extra_a) / limit_a)
    kinds = np.where(plane, PLANE, np.where(extra_a > 0, RAISE, LOWER))
    flagged = np.flatnonzero(moved | tilted)
    return Detection(
        list(_events(orbits.seconds, flagged, kinds, extra_a, extra_i)),
        int(judged.sum()),
        len(flagged),
    )


def _is_step(extra: Floats, lasting: Floats, limit: Floats) -> Flags:
    """Large enough, and most of it still there afterwards; a single bad orbit jumps back."""
    result: Flags = (
        (np.abs(extra) > limit)
        & (np.sign(extra) == np.sign(lasting))
        & (np.abs(lasting) > LASTING_SHARE * np.abs(extra))
    )
    return result


def _events(
    seconds: Floats,
    flagged: npt.NDArray[np.int64],
    kinds: npt.NDArray[np.str_],
    extra_a: Floats,
    extra_i: Floats,
) -> Iterator[Manoeuvre]:
    """Join flagged steps of one kind that follow each other, e.g. weeks of slow raising."""
    group: list[int] = []
    for step in [*flagged.tolist(), None]:
        if group and (
            step is None
            or kinds[step] != kinds[group[-1]]
            or seconds[step] - seconds[group[-1] + 1] > SAME_EVENT_DAYS * DAY
        ):
            yield Manoeuvre(
                float(seconds[group[0]]),
                float(seconds[group[-1] + 1]),
                float(extra_a[group].sum()),
                float(extra_i[group].sum()),
                str(kinds[group[0]]),
            )
            group = []
        if step is not None:
            group.append(step)


# ---------------------------------------------------------------- tables


def split_by_object(elements: pa.Table) -> Iterator[tuple[int, Orbits]]:
    ordered = elements.sort_by([("norad_id", "ascending"), ("epoch", "ascending")])
    ids = ordered.column("norad_id").to_numpy()
    seconds = ordered.column("epoch").cast(pa.int64()).to_numpy() / 1e6
    sma = semi_major_axis_km(ordered.column("mean_motion").to_numpy())
    perigee = sma * (1 - ordered.column("eccentricity").to_numpy()) - EARTH_RADIUS_KM
    inclination = ordered.column("inclination").to_numpy()
    edges = [0, *(np.flatnonzero(np.diff(ids)) + 1).tolist(), len(ids)]
    for start, end in pairwise(edges):
        part = slice(start, end)
        yield int(ids[start]), Orbits(seconds[part], sma[part], perigee[part], inclination[part])


def group_of(row: Mapping[str, Any]) -> str:
    """What kind of object a SATCAT row describes."""
    if row["norad_id"] in STATIONS:
        return "space station"
    if row["object_type"] != "PAY":
        return {"DEB": "debris", "R/B": "rocket body"}.get(str(row["object_type"]), "unknown")
    if str(row["object_name"] or "").startswith("STARLINK"):
        return "Starlink"
    return "other active" if is_active(row["ops_status_code"]) else "inactive satellite"


_MANOEUVRE_FIELDS: list[pa.Field[Any]] = [
    pa.field("norad_id", pa.int64()),
    pa.field("object_name", pa.string()),
    pa.field("object_group", pa.string()),
    pa.field("start", pa.timestamp("us", "UTC")),
    pa.field("end", pa.timestamp("us", "UTC")),
    pa.field("type", pa.string()),
    pa.field("delta_a_km", pa.float64()),
    pa.field("delta_i_deg", pa.float64()),
]
_QUALITY_FIELDS: list[pa.Field[Any]] = [
    pa.field("object_group", pa.string()),
    pa.field("objects", pa.int64()),
    pa.field("objects_flagged", pa.int64()),
    pa.field("steps", pa.int64()),
    pa.field("steps_flagged", pa.int64()),
    pa.field("flagged_share", pa.float64()),
    pa.field("manoeuvres", pa.int64()),
    pa.field("raises", pa.int64()),
    pa.field("lowers", pa.int64()),
    pa.field("plane_changes", pa.int64()),
    pa.field("per_object_year", pa.float64()),
    pa.field("median_step_m", pa.float64()),
]


def analyse(elements: pa.Table, satcat: pa.Table) -> dict[str, pa.Table]:
    known = {
        row["norad_id"]: row
        for row in satcat.select(
            ["norad_id", "object_name", "object_type", "ops_status_code"]
        ).to_pylist()
    }
    rows: list[dict[str, Any]] = []
    totals: dict[str, dict[str, Any]] = {}
    for norad_id, orbits in split_by_object(elements):
        about = known.get(norad_id)
        found = detect(orbits)
        if about is None or found.steps == 0:
            continue
        group = group_of(about)
        total = totals.setdefault(
            group, {"objects": 0, "objects_flagged": 0, "steps": 0, "flagged": 0, "years": 0.0}
        )
        total["objects"] += 1
        total["objects_flagged"] += bool(found.manoeuvres)
        total["steps"] += found.steps
        total["flagged"] += found.flagged
        total["years"] += float(orbits.seconds[-1] - orbits.seconds[0]) / DAY / 365.25
        rows += [
            {
                "norad_id": norad_id,
                "object_name": about["object_name"],
                "object_group": group,
                "start": datetime.fromtimestamp(m.start, UTC),
                "end": datetime.fromtimestamp(m.end, UTC),
                "type": m.kind,
                "delta_a_km": m.delta_a_km,
                "delta_i_deg": m.delta_i_deg,
            }
            for m in found.manoeuvres
        ]
    if not totals:
        raise AnalyticsError("no object has enough element sets")
    return {
        "manoeuvres": pa.Table.from_pylist(rows, pa.schema(_MANOEUVRE_FIELDS)),
        "manoeuvre_quality": pa.Table.from_pylist(
            [_quality(group, totals[group], rows) for group in sorted(totals)],
            pa.schema(_QUALITY_FIELDS),
        ),
    }


def _quality(
    group: str, total: Mapping[str, Any], rows: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    members = [row for row in rows if row["object_group"] == group]
    heights = [abs(row["delta_a_km"]) * 1000 for row in members if row["type"] != PLANE]
    return {
        "object_group": group,
        "objects": total["objects"],
        "objects_flagged": total["objects_flagged"],
        "steps": total["steps"],
        "steps_flagged": total["flagged"],
        "flagged_share": total["flagged"] / total["steps"],
        "manoeuvres": len(members),
        "raises": sum(row["type"] == RAISE for row in members),
        "lowers": sum(row["type"] == LOWER for row in members),
        "plane_changes": sum(row["type"] == PLANE for row in members),
        "per_object_year": len(members) / total["years"],
        "median_step_m": float(np.median(heights)) if heights else None,
    }


def check_false_alarms(quality: pa.Table) -> CheckResult:
    """DQ-13: objects without an engine must hardly ever be flagged."""
    rows = [row for row in quality.to_pylist() if row["object_group"] in PASSIVE_GROUPS]
    steps = sum(row["steps"] for row in rows)
    flagged = sum(row["steps_flagged"] for row in rows)
    share = flagged / steps if steps else 1.0
    return CheckResult(
        "DQ-13",
        Severity.WARN,
        share < MAX_FALSE_SHARE,
        "manoeuvres",
        f"{flagged} of {steps} steps of debris and rocket bodies flagged ({share:.3%}), "
        f"must be below {MAX_FALSE_SHARE:.0%}",
    )


# ---------------------------------------------------------------- run


@dataclass(frozen=True)
class Result:
    tables: dict[str, pa.Table]
    check: CheckResult
    merge_commit: str | None  # None: main already has these tables


def run(
    repo: lakefs.Repository, *, now: datetime | None = None, default_branch: str = "main"
) -> Result:
    """Search the history at one commit of main and merge the tables."""
    commit_id = repo.branch(default_branch).head.get_commit().id
    ref = repo.ref(commit_id)
    satcat = from_parquet(get_object(ref, SILVER_SATCAT_PATH), SATCAT_SCHEMA)
    computed = analyse(read_history(ref), satcat)
    check = check_false_alarms(computed["manoeuvre_quality"])
    tables = {f"gold/{name}/data.parquet": table for name, table in computed.items()}
    if already_published(ref, tables):
        return Result(computed, check, None)
    merge_commit = publish_tables(
        repo,
        commit_id,
        tables,
        f"{computed['manoeuvres'].num_rows} manoeuvres",
        metadata={"checks": f"{check.check}: {check.detail}"},
        now=now,
        default_branch=default_branch,
    )
    return Result(computed, check, merge_commit)


def print_result(result: Result) -> None:
    rows = result.tables["manoeuvres"].to_pylist()
    print(f"{len(rows)} manoeuvres")
    print(
        "  kind of object       objects  with any   steps flagged   raise   lower   plane"
        "   per year   typical size"
    )
    for q in result.tables["manoeuvre_quality"].to_pylist():
        size = "-" if q["median_step_m"] is None else f"{q['median_step_m']:.0f} m"
        print(
            f"  {q['object_group']:18s} {q['objects']:9d} {q['objects_flagged']:9d} "
            f"{q['flagged_share']:15.3%} {q['raises']:7d} {q['lowers']:7d} "
            f"{q['plane_changes']:7d} {q['per_object_year']:10.1f} {size:>14s}"
        )
    for norad_id, name in STATIONS.items():
        mine = [row for row in rows if row["norad_id"] == norad_id]
        recent = ", ".join(f"{r['start']:%Y-%m-%d} {r['delta_a_km']:+.1f} km" for r in mine[-6:])
        print(f"  {name}: {len(mine)}, last: {recent or 'none'}")
    false = [row for row in rows if row["object_group"] in PASSIVE_GROUPS]
    for row in sorted(false, key=lambda r: -abs(r["delta_a_km"]))[:5]:
        print(
            f"  false alarm: {row['norad_id']} {row['object_name']} {row['start']:%Y-%m-%d} "
            f"{row['type']} {row['delta_a_km'] * 1000:+.0f} m {row['delta_i_deg']:+.4f} deg"
        )
    print(
        f"  {'ok  ' if result.check.passed else 'WARN'} {result.check.check} {result.check.detail}"
    )
    if result.merge_commit is None:
        print("nothing new: main already has these tables")
    else:
        print(f"merged into main as {result.merge_commit}")


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m analytics.manoeuvres", description=__doc__).parse_args(
        argv
    )
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    try:
        result = run(repo)
    except AnalyticsError as exc:
        print(f"NOT PUBLISHED: {exc}", file=sys.stderr)
        return 1
    print_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
