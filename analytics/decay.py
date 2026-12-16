"""How fast objects sink, and how much faster during geomagnetic storms (FR-AN3, FR-AN4).

A storm heats the upper atmosphere, which expands; objects in low orbits fly through denser air and
lose height faster. The question is by how much. ADR-0013 explains the method:

1. The height of an orbit is its semi-major axis. Every object of the two-year history gets one
   value per midnight, interpolated between its element sets.
2. Only objects that cannot steer are compared: debris and rocket bodies.
3. For every storm, the height lost in the 3 days after it began is compared with what the *same*
   objects lost per day on calm days up to 15 days before and after.
4. The same calculation on calm days must give a factor of 1. It is published with the results.

Written to main: `gold/storms`, `gold/decay_tracks`, `gold/storm_impact` (factor per altitude band
and storm level) and `gold/storm_response` (factor per day around the start of a storm).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import pairwise
from typing import Any

import httpx
import lakefs
import numpy as np
import numpy.typing as npt
import pyarrow as pa

from analytics.population import AnalyticsError
from analytics.publish import already_published, publish_tables
from analytics.storms import STORM_KP, KpValue, Storm, find_storms, read_kp
from ingest.history_lake import SILVER_HISTORY_PREFIX
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.omm import SCHEMA
from ingest.satcat import SATCAT_SCHEMA, SILVER_SATCAT_PATH
from ingest.silver import from_parquet
from spaceweather.store import Store
from validate.physics import EARTH_RADIUS_KM, semi_major_axis_km

type Floats = npt.NDArray[np.float64]

DAY = 86_400.0
MAX_STEP_DAYS = 2.0  # no value between element sets that are further apart
OUTLIER_WINDOW = 9  # element sets
OUTLIER_KM = 0.1
OUTLIER_SPREADS = 8.0

BANDS_KM = (300, 400, 500, 600, 700, 800, 1000)
EFFECT_DAYS = 3
BASELINE_DAYS = 15
MIN_BASELINE_DAYS = 5
CALM_KP = 4.0
DAYS_AROUND = (-5, 11)
MIN_OBJECTS = 5
MIN_STORMS = 10  # fewer say nothing about the next one
MIN_LOSS_M = 0.5  # per day; a factor of less than this is noise
RESAMPLES = 2_000
SEED = 20_261_216

CALM = "calm days"
LEVELS = {"G1": "G1", "G2": "G2", "G3": "G3 or more", "G4": "G3 or more", "G5": "G3 or more"}
ALL_STORMS = "all storms"


# ---------------------------------------------------------------- orbits


@dataclass(frozen=True)
class Track:
    """Semi-major axis of one object over time, without outliers."""

    norad_id: int
    seconds: Floats  # since 1970, ascending
    sma_km: Floats
    perigee_km: Floats

    def height(self, at: Floats) -> Floats:
        """Semi-major axis at any times; NaN outside the data and in long gaps."""
        return self._at(at, self.sma_km)

    def perigee(self, at: Floats) -> Floats:
        return self._at(at, self.perigee_km)

    def _at(self, at: Floats, values: Floats) -> Floats:
        after = np.searchsorted(self.seconds, at)
        inside = (after > 0) & (after < len(self.seconds))
        right = np.clip(after, 1, len(self.seconds) - 1)
        near = self.seconds[right] - self.seconds[right - 1] <= MAX_STEP_DAYS * DAY
        result = np.interp(at, self.seconds, values)
        result[~(inside & near)] = np.nan
        return result


def build_tracks(elements: pa.Table) -> list[Track]:
    """One track per object with at least a few element sets."""
    ordered = elements.sort_by([("norad_id", "ascending"), ("epoch", "ascending")])
    ids = ordered.column("norad_id").to_numpy()
    seconds = ordered.column("epoch").cast(pa.int64()).to_numpy() / 1e6
    sma = semi_major_axis_km(ordered.column("mean_motion").to_numpy())
    perigee = sma * (1 - ordered.column("eccentricity").to_numpy()) - EARTH_RADIUS_KM
    tracks = []
    edges = [0, *(np.flatnonzero(np.diff(ids)) + 1), len(ids)]
    for start, end in pairwise(edges):
        if end - start < OUTLIER_WINDOW:
            continue
        keep = np.flatnonzero(_plausible(sma[start:end])) + start
        tracks.append(Track(int(ids[start]), seconds[keep], sma[keep], perigee[keep]))
    return tracks


def _plausible(values: Floats) -> npt.NDArray[np.bool_]:
    """False for single element sets far off their neighbours, e.g. of a confused object."""
    half = OUTLIER_WINDOW // 2
    padded = np.pad(values, half, mode="reflect", reflect_type="odd")
    middle = np.median(np.lib.stride_tricks.sliding_window_view(padded, OUTLIER_WINDOW), axis=1)
    distance = np.abs(values - middle)
    plausible: npt.NDArray[np.bool_] = distance <= max(
        OUTLIER_KM, OUTLIER_SPREADS * float(np.median(distance))
    )
    return plausible


def midnights(start: datetime, end: datetime) -> Floats:
    first = np.ceil(start.timestamp() / DAY) * DAY
    return np.arange(first, end.timestamp(), DAY)


def decay_tracks(tracks: Sequence[Track], kp: Sequence[KpValue], days: Floats) -> pa.Table:
    """Object x day: height, perigee and change until the next midnight, with the day's Kp."""
    strongest = daily_kp(kp, days)
    tables = []
    for track in tracks:
        sma = track.height(days)
        rows = np.flatnonzero(np.isfinite(sma[:-1]) & np.isfinite(sma[1:]))
        tables.append(
            pa.table(
                {
                    "norad_id": pa.array(np.full(len(rows), track.norad_id), pa.int64()),
                    "day": pa.array((days[rows] / DAY).astype(np.int32), pa.int32()).cast(
                        pa.date32()
                    ),
                    "altitude_km": sma[rows] - EARTH_RADIUS_KM,
                    "perigee_km": track.perigee(days)[rows],
                    "change_km": sma[rows + 1] - sma[rows],
                    "kp_daily_max": pa.array(strongest[rows], from_pandas=True),
                }
            )
        )
    return pa.concat_tables(tables)


def daily_kp(kp: Sequence[KpValue], days: Floats) -> Floats:
    """Strongest Kp of each UTC day; NaN without data."""
    result = np.full(len(days), np.nan)
    position = {int(day): index for index, day in enumerate(days)}
    for value in kp:
        index = position.get(int(value.ts.timestamp() // DAY * DAY))
        if index is not None:
            result[index] = np.fmax(result[index], value.kp)
    return result


# ---------------------------------------------------------------- storms against calm days


@dataclass(frozen=True)
class Event:
    """A storm, or a calm moment that is treated like one to test the method."""

    group: str
    start: float  # seconds since 1970


@dataclass(frozen=True)
class Response:
    """Metres per day of every object around one event; rows are objects."""

    event: Event
    band: npt.NDArray[np.int64]  # lower edge, -1: outside all bands
    baseline: Floats
    daily: Floats  # column per day in DAYS_AROUND

    @property
    def effect(self) -> Floats:
        first = -DAYS_AROUND[0]
        mean: Floats = self.daily[:, first : first + EFFECT_DAYS].mean(axis=1)
        return mean


def calm_days(strongest: Floats) -> npt.NDArray[np.bool_]:
    """Days without activity, the day before included, and not within the effect of a storm."""
    calm = strongest < CALM_KP
    calm[1:] &= calm[:-1]
    calm[0] = False
    for day in np.flatnonzero(strongest >= STORM_KP):
        calm[day : day + EFFECT_DAYS + 1] = False
    result: npt.NDArray[np.bool_] = calm
    return result


def calm_events(days: Floats, calm: npt.NDArray[np.bool_]) -> list[Event]:
    """Starts of calm stretches as long as the effect of a storm, without overlap."""
    events = []
    index = 0
    while index + EFFECT_DAYS <= len(days):
        if calm[index : index + EFFECT_DAYS].all():
            events.append(Event(CALM, float(days[index])))
            index += EFFECT_DAYS
        else:
            index += 1
    return events


def respond(
    tracks: Sequence[Track], event: Event, days: Floats, calm: npt.NDArray[np.bool_]
) -> Response:
    """Change of height per day around `event`, and on the calm days near it."""
    effect_end = event.start + EFFECT_DAYS * DAY
    near = np.abs(days - event.start) <= BASELINE_DAYS * DAY
    outside = (days + DAY <= event.start) | (days >= effect_end)
    reference = np.flatnonzero((near & calm & outside)[:-1])
    around = event.start + np.arange(DAYS_AROUND[0], DAYS_AROUND[1] + 1, dtype=np.float64) * DAY

    bands, baselines, dailies = [], [], []
    for track in tracks:
        at_midnight = track.height(days[[*reference, *(reference + 1)]]).reshape(2, -1)
        changes = (at_midnight[1] - at_midnight[0]) * 1000
        changes = changes[np.isfinite(changes)]
        heights = track.height(around)
        altitude = heights[-DAYS_AROUND[0]] - EARTH_RADIUS_KM
        inside = BANDS_KM[0] <= altitude < BANDS_KM[-1]  # False for NaN
        enough = len(changes) >= MIN_BASELINE_DAYS
        bands.append(
            BANDS_KM[int(np.searchsorted(BANDS_KM, altitude, side="right")) - 1]
            if inside and enough
            else -1
        )
        baselines.append(changes.mean() if enough else np.nan)
        dailies.append(np.diff(heights) * 1000)
    return Response(event, np.array(bands), np.array(baselines), np.array(dailies))


@dataclass(frozen=True)
class Medians:
    """One event in one band: the typical object before and during it."""

    baseline: float
    during: float
    objects: int


def medians(
    responses: Iterable[Response], band: int, during: Callable[[Response], Floats]
) -> list[Medians]:
    result = []
    for response in responses:
        values = during(response)
        usable = (response.band == band) & np.isfinite(values)
        if usable.sum() >= MIN_OBJECTS:
            result.append(
                Medians(
                    float(np.median(response.baseline[usable])),
                    float(np.median(values[usable])),
                    int(usable.sum()),
                )
            )
    return result


def factor(events: Sequence[Medians]) -> tuple[float, float, float]:
    """Loss of height during events relative to calm days, with a 95% interval.

    The interval comes from drawing the events again at random: objects of one storm are not
    independent of each other, storms are.
    """
    before = np.array([event.baseline for event in events])
    during = np.array([event.during for event in events])
    draws = np.random.default_rng(SEED).integers(0, len(events), (RESAMPLES, len(events)))
    factors = during[draws].sum(axis=1) / before[draws].sum(axis=1)
    low, high = np.percentile(factors, [2.5, 97.5])
    return float(during.sum() / before.sum()), float(low), float(high)


def measurable_bands(responses: Sequence[Response]) -> list[int]:
    """Bands in which objects sink enough on calm days for a factor to mean something."""
    bands = []
    for band in BANDS_KM[:-1]:
        events = medians(responses, band, lambda r: r.effect)
        if events and np.mean([event.baseline for event in events]) <= -MIN_LOSS_M:
            bands.append(band)
    return bands


def groups(responses: Sequence[Response]) -> dict[str, list[Response]]:
    """Responses by level, all storms together, and the calm days."""
    result: dict[str, list[Response]] = {}
    for response in responses:
        result.setdefault(response.event.group, []).append(response)
    result[ALL_STORMS] = [r for r in responses if r.event.group != CALM]
    return result


_IMPACT_FIELDS: list[pa.Field[Any]] = [
    pa.field("band_km", pa.int64()),
    pa.field("storm_level", pa.string()),
    pa.field("storms", pa.int64()),
    pa.field("objects", pa.int64()),  # median number per storm
    pa.field("calm_m_per_day", pa.float64()),
    pa.field("storm_m_per_day", pa.float64()),
    pa.field("factor", pa.float64()),
    pa.field("factor_low", pa.float64()),
    pa.field("factor_high", pa.float64()),
]
IMPACT_SCHEMA = pa.schema(_IMPACT_FIELDS)
_RESPONSE_FIELDS: list[pa.Field[Any]] = [
    pa.field("band_km", pa.int64()),
    pa.field("storm_level", pa.string()),
    pa.field("day", pa.int64()),  # 0: first 24 hours of the storm
    pa.field("storms", pa.int64()),
    pa.field("factor", pa.float64()),
    pa.field("factor_low", pa.float64()),
    pa.field("factor_high", pa.float64()),
]
RESPONSE_SCHEMA = pa.schema(_RESPONSE_FIELDS)


def storm_impact(responses: Sequence[Response]) -> pa.Table:
    rows = []
    for level, members, band in _comparisons(responses):
        events = medians(members, band, lambda r: r.effect)
        if len(events) < MIN_STORMS:
            continue
        value, low, high = factor(events)
        rows.append(
            {
                "band_km": band,
                "storm_level": level,
                "storms": len(events),
                "objects": int(np.median([event.objects for event in events])),
                "calm_m_per_day": float(np.mean([event.baseline for event in events])),
                "storm_m_per_day": float(np.mean([event.during for event in events])),
                "factor": value,
                "factor_low": low,
                "factor_high": high,
            }
        )
    return pa.Table.from_pylist(rows, IMPACT_SCHEMA).sort_by(
        [("band_km", "ascending"), ("storm_level", "ascending")]
    )


def _comparisons(
    responses: Sequence[Response],
) -> Iterator[tuple[str, list[Response], int]]:
    """(level, events, band) for every band with enough storms and enough loss."""
    by_level = groups(responses)
    for band in measurable_bands(responses):
        if len(medians(by_level[ALL_STORMS], band, lambda r: r.effect)) >= MIN_STORMS:
            for level, members in by_level.items():
                yield level, members, band


def _on_day(column: int, response: Response) -> Floats:
    daily: Floats = response.daily[:, column]
    return daily


def storm_response(responses: Sequence[Response]) -> pa.Table:
    rows = []
    for level, members, band in _comparisons(responses):
        for column, day in enumerate(range(*DAYS_AROUND)):
            events = medians(members, band, partial(_on_day, column))
            if len(events) < MIN_STORMS:
                continue
            value, low, high = factor(events)
            rows.append(
                {
                    "band_km": band,
                    "storm_level": level,
                    "day": day,
                    "storms": len(events),
                    "factor": value,
                    "factor_low": low,
                    "factor_high": high,
                }
            )
    return pa.Table.from_pylist(rows, RESPONSE_SCHEMA).sort_by(
        [("band_km", "ascending"), ("storm_level", "ascending"), ("day", "ascending")]
    )


# ---------------------------------------------------------------- run


@dataclass(frozen=True)
class Result:
    tables: dict[str, pa.Table]
    passive_objects: int
    merge_commit: str | None  # None: main already has these tables


def storms_table(storms: Sequence[Storm]) -> pa.Table:
    return pa.table(
        {
            "start": pa.array([s.start for s in storms], pa.timestamp("us", "UTC")),
            "end": pa.array([s.end for s in storms], pa.timestamp("us", "UTC")),
            "max_kp": pa.array([s.max_kp for s in storms], pa.float64()),
            "level": pa.array([s.level for s in storms], pa.string()),
        }
    )


def analyse(
    elements: pa.Table, passive: set[int], kp: Sequence[KpValue]
) -> tuple[dict[str, pa.Table], int]:
    """All four tables, and the number of objects that cannot steer."""
    tracks = build_tracks(elements)
    unsteered = [track for track in tracks if track.norad_id in passive]
    storms = find_storms(kp)
    if not unsteered or not storms:
        raise AnalyticsError(f"{len(unsteered)} passive objects and {len(storms)} storms")
    days = midnights(kp[0].ts, kp[-1].ts)
    calm = calm_days(daily_kp(kp, days))
    events = [Event(LEVELS[storm.level], storm.start.timestamp()) for storm in storms]
    events += calm_events(days, calm)
    responses = [respond(unsteered, event, days, calm) for event in events]
    return {
        "storms": storms_table(storms),
        "decay_tracks": decay_tracks(tracks, kp, days),
        "storm_impact": storm_impact(responses),
        "storm_response": storm_response(responses),
    }, len(unsteered)


def read_history(ref: lakefs.Reference) -> pa.Table:
    tables = [
        from_parquet(get_object(ref, item.path), SCHEMA).select(
            ["norad_id", "epoch", "mean_motion", "eccentricity", "inclination"]
        )
        for item in ref.objects(prefix=f"{SILVER_HISTORY_PREFIX}/")
    ]
    if not tables:
        raise AnalyticsError("main has no GP history; run `make pipeline SOURCE=history` first")
    return pa.concat_tables(tables)


def run(
    repo: lakefs.Repository,
    store: Store,
    *,
    now: datetime | None = None,
    default_branch: str = "main",
) -> Result:
    """Compute from one commit of main and one read of the Kp archive, and merge the tables."""
    commit_id = repo.branch(default_branch).head.get_commit().id
    ref = repo.ref(commit_id)
    elements = read_history(ref)
    satcat = from_parquet(get_object(ref, SILVER_SATCAT_PATH), SATCAT_SCHEMA)
    kinds = satcat.select(["norad_id", "object_type"]).to_pylist()
    passive = {int(row["norad_id"]) for row in kinds if row["object_type"] in {"DEB", "R/B"}}

    epochs = np.sort(elements.column("epoch").cast(pa.int64()).to_numpy()) / 1e6
    start, end = (datetime.fromtimestamp(float(epochs[i]), UTC) for i in (0, -1))
    kp = read_kp(store, start, end + timedelta(days=1))
    if not kp:
        raise AnalyticsError("no Kp for the time of the history; run `make space-weather-history`")

    computed, objects = analyse(elements, passive, kp)
    tables = {f"gold/{name}/data.parquet": table for name, table in computed.items()}
    if already_published(ref, tables):
        return Result(computed, objects, None)
    title = f"storms and decay, {start:%Y-%m-%d} to {end:%Y-%m-%d}"
    merge_commit = publish_tables(
        repo, commit_id, tables, title, now=now, default_branch=default_branch
    )
    return Result(computed, objects, merge_commit)


def print_result(result: Result) -> None:
    storms = result.tables["storms"].to_pylist()
    tracks = result.tables["decay_tracks"]
    by_level = {level: sum(s["level"] == level for s in storms) for level in sorted(LEVELS)}
    print(f"{len(storms)} storms: " + ", ".join(f"{n} {level}" for level, n in by_level.items()))
    strongest = sorted(storms, key=lambda s: -s["max_kp"])[:3]
    print(
        "  strongest: "
        + ", ".join(f"{s['start']:%Y-%m-%d} Kp {s['max_kp']:.2f}" for s in strongest)
    )
    print(f"{tracks.num_rows} days of tracks; {result.passive_objects} objects cannot steer")
    print(f"height lost in the first {EFFECT_DAYS} days of a storm, against calm days near it:")
    print("  altitude       storms of     storms  objects   calm m/day  storm m/day   factor (95%)")
    for row in result.tables["storm_impact"].to_pylist():
        upper = BANDS_KM[BANDS_KM.index(row["band_km"]) + 1]
        print(
            f"  {row['band_km']:4d}-{upper:4d} km  {row['storm_level']:12s} {row['storms']:7d} "
            f"{row['objects']:8d} {-row['calm_m_per_day']:12.1f} {-row['storm_m_per_day']:12.1f}   "
            f"{row['factor']:.2f} ({row['factor_low']:.2f} to {row['factor_high']:.2f})"
        )
    print("factor per day since the start, storms of G3 or more:")
    strong = [
        row
        for row in result.tables["storm_response"].to_pylist()
        if row["storm_level"] == LEVELS["G3"]
    ]
    for band in sorted({row["band_km"] for row in strong}):
        days = {row["day"]: row for row in strong if row["band_km"] == band}
        curve = " ".join(f"{day:+d}:{row['factor']:.1f}" for day, row in days.items())
        first = f"first day {days[0]['factor_low']:.2f} to {days[0]['factor_high']:.2f}"
        print(f"  from {band:4d} km  {curve}  ({first})")
    if result.merge_commit is None:
        print("nothing new: main already has these tables")
    else:
        print(f"merged into main as {result.merge_commit}")


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m analytics.decay", description=__doc__).parse_args(argv)
    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    try:
        result = run(repo, Store())
    except AnalyticsError as exc:
        print(f"NOT PUBLISHED: {exc}", file=sys.stderr)
        return 1
    except httpx.TransportError as exc:
        print(f"QuestDB: {exc}\nis the platform running? (make up)", file=sys.stderr)
        return 1
    print_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
