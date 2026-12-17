"""The screening method (FR-SCR3 to FR-SCR5, ADR-0009): pure numerics, no lake and no Ray.

For every coarse step of `step_s` seconds:

1. **Propagate** all objects with SGP4 (vectorised).
2. **Search** a k-d tree for pairs within `report_km + margin_km` plus the distance the two
   fastest objects can close in half a step. No pair can pass between two steps unseen.
3. **Filter** those pairs assuming straight relative motion within the half step. Two objects that
   are near each other feel almost the same gravity, so the assumption is good to far less than
   `margin_km`; it removes nearly all pairs.
4. **Refine** what is left with SGP4 itself: find the moment where the relative position is
   perpendicular to the relative velocity, which is the closest approach.

An approach belongs to the step nearest to it, so a range of steps can be screened on its own and
the results of all ranges can be concatenated and deduplicated.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
from scipy.spatial import cKDTree
from sgp4.api import WGS72, Satrec, SatrecArray, jday

type Floats = npt.NDArray[np.float64]
type Ints = npt.NDArray[np.int64]

SGP4_EPOCH = datetime(1949, 12, 31, tzinfo=UTC)
SECONDS_PER_DAY = 86_400.0
MINUTES_PER_DAY = 1_440.0
EARTH_MU = 398_600.8  # km3/s2, WGS-72 like SGP4
STEPS_PER_BATCH = 60  # positions of all objects for 60 steps fit in about 100 MB

NEWTON_STEPS = 12
CONVERGED_S = 1e-4
SLOW_KMS = 0.5
SAME_APPROACH_S = 1.0

_FIELDS: list[pa.Field[Any]] = [
    pa.field("primary_id", pa.int64(), nullable=False),  # the smaller catalog number
    pa.field("secondary_id", pa.int64(), nullable=False),
    pa.field("tca", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("miss_km", pa.float64(), nullable=False),
    pa.field("rel_speed_kms", pa.float64(), nullable=False),
    pa.field("primary_age_h", pa.float64(), nullable=False),  # element age at TCA
    pa.field("secondary_age_h", pa.float64(), nullable=False),
]
CONJUNCTION_SCHEMA = pa.schema(_FIELDS)


@dataclass(frozen=True)
class Settings:
    start: datetime
    hours: float = 72.0
    step_s: float = 30.0
    report_km: float = 5.0
    margin_km: float = 1.0

    @property
    def horizon_s(self) -> float:
        return self.hours * 3600.0

    @property
    def steps(self) -> int:
        """Coarse steps, the first at `start`; together they cover the whole horizon."""
        return int(np.ceil(self.horizon_s / self.step_s)) + 1


@dataclass(frozen=True)
class Counts:
    """How much work each stage did."""

    steps: int = 0
    pairs: int = 0  # found by the tree
    candidates: int = 0  # left after the straight-line filter
    lost_objects: int = 0  # no orbit any more at some step, usually because it decayed

    def __add__(self, other: Counts) -> Counts:
        return Counts(
            steps=self.steps + other.steps,
            pairs=self.pairs + other.pairs,
            candidates=self.candidates + other.candidates,
            lost_objects=max(self.lost_objects, other.lost_objects),
        )


@dataclass(frozen=True)
class Approaches:
    """Refined closest approaches: indexes into the catalog, seconds from the start."""

    first: Ints
    second: Ints
    tca_s: Floats
    miss_km: Floats
    speed_kms: Floats


@dataclass(frozen=True)
class Catalog:
    """Mean elements as plain arrays in SGP4 units, so a catalog is cheap to send to a worker."""

    norad_id: Ints
    epoch_days: Floats  # since SGP4_EPOCH
    bstar: Floats
    eccentricity: Floats
    arg_perigee: Floats
    inclination: Floats
    mean_anomaly: Floats
    mean_motion: Floats  # rad/min
    raan: Floats

    @classmethod
    def from_table(cls, elements: pa.Table) -> Catalog:
        """From rows of `silver/gp_elements` or `silver/gp_derived`."""

        def column(name: str) -> Floats:
            return np.asarray(elements.column(name).to_numpy(), dtype=np.float64)

        epoch_us = elements.column("epoch").cast(pa.int64()).to_numpy()
        offset_us = int(SGP4_EPOCH.timestamp()) * 1_000_000
        return cls(
            norad_id=elements.column("norad_id").to_numpy().astype(np.int64),
            epoch_days=(epoch_us - offset_us) / (SECONDS_PER_DAY * 1e6),
            bstar=column("bstar"),
            eccentricity=column("eccentricity"),
            arg_perigee=np.radians(column("arg_perigee")),
            inclination=np.radians(column("inclination")),
            mean_anomaly=np.radians(column("mean_anomaly")),
            mean_motion=column("mean_motion") * 2.0 * np.pi / MINUTES_PER_DAY,
            raan=np.radians(column("raan")),
        )

    def __len__(self) -> int:
        return len(self.norad_id)

    def satellites(self) -> list[Satrec]:
        """SGP4 records. The catalog number is not passed on: SGP4 limits it to 339,999."""
        columns = [getattr(self, f.name).tolist() for f in fields(self) if f.name != "norad_id"]
        satellites: list[Satrec] = []
        for epoch, bstar, e, argp, inc, anomaly, motion, raan in zip(*columns, strict=True):
            satellite = Satrec()
            # The two zeros are the derivatives of mean motion, which SGP4 does not use.
            satellite.sgp4init(
                WGS72, "i", 0, epoch, bstar, 0.0, 0.0, e, argp, inc, anomaly, motion, raan
            )
            satellites.append(satellite)
        return satellites


def in_orbit(position: Floats, velocity: Floats) -> npt.NDArray[np.bool_]:
    """Slower than escape speed. SGP4 can give a decayed object millions of km/s without an error.

    The search distance follows the fastest objects, so one of those would pair every object with
    every other one: 7 GB per worker.
    """
    distance = np.sqrt(np.einsum("...i,...i->...", position, position))
    bound: npt.NDArray[np.bool_] = (
        np.einsum("...i,...i->...", velocity, velocity) * distance < 2.0 * EARTH_MU
    )
    return bound


def tree_pairs(position: Floats, velocity: Floats, half_step: float, limit: float) -> Ints:
    """Pairs of rows near enough that they could come within `limit` in this half step."""
    speed = np.sqrt(np.einsum("ij,ij->i", velocity, velocity))
    fastest_pair = float(np.partition(speed, -2)[-2:].sum())
    radius = limit + fastest_pair * half_step
    pairs: Ints = cKDTree(position).query_pairs(radius, output_type="ndarray")
    return pairs


def straight_line(
    distance: Floats, closing: Floats, half_step: float, limit: float
) -> tuple[npt.NDArray[np.bool_], Floats]:
    """Which pairs come within `limit` if they keep their velocity, and the time of it."""
    speed_squared = np.maximum(np.einsum("ij,ij->i", closing, closing), 1e-12)
    offset = np.clip(
        -np.einsum("ij,ij->i", distance, closing) / speed_squared, -half_step, half_step
    )
    nearest = distance + closing * offset[:, None]
    return np.einsum("ij,ij->i", nearest, nearest) < limit**2, offset


class Screener:
    """Screens ranges of coarse steps for one catalog and one window."""

    def __init__(self, catalog: Catalog, settings: Settings) -> None:
        self.catalog = catalog
        self.settings = settings
        self.satellites = catalog.satellites()
        self.array = SatrecArray(self.satellites)
        start = settings.start.astimezone(UTC)
        self.start_jd, self.start_fraction = jday(
            start.year,
            start.month,
            start.day,
            start.hour,
            start.minute,
            start.second + start.microsecond / 1e6,
        )

    # ------------------------------------------------------------------ public

    def screen(self, steps: range) -> tuple[pa.Table, Counts]:
        """Conjunctions whose closest approach is nearest to one of `steps`."""
        parts: list[Approaches] = []
        counts = Counts()
        for batch_start in range(steps.start, steps.stop, STEPS_PER_BATCH):
            batch = range(batch_start, min(batch_start + STEPS_PER_BATCH, steps.stop))
            for approaches, step_counts in self._screen_batch(batch):
                parts.append(approaches)
                counts += step_counts
        return self._to_table(parts), counts

    # ------------------------------------------------------------------ stages

    def _screen_batch(self, batch: range) -> Iterator[tuple[Approaches, Counts]]:
        times = np.arange(batch.start, batch.stop) * self.settings.step_s
        fractions = self.start_fraction + times / SECONDS_PER_DAY
        errors, positions, velocities = self.array.sgp4(
            np.full(len(times), self.start_jd), fractions
        )
        usable = (errors == 0) & in_orbit(positions, velocities)
        for index, time_s in enumerate(times.tolist()):
            alive = np.flatnonzero(usable[:, index])
            first, second, offset, pairs = self._candidates(
                np.ascontiguousarray(positions[alive, index]),
                np.ascontiguousarray(velocities[alive, index]),
            )
            lost = len(self.catalog) - len(alive)
            yield (
                self._refine(alive[first], alive[second], time_s, offset),
                Counts(steps=1, pairs=pairs, candidates=len(first), lost_objects=lost),
            )

    def _candidates(self, position: Floats, velocity: Floats) -> tuple[Ints, Ints, Floats, int]:
        """Pairs that may pass within the reported distance in this step, with the time offset."""
        half_step = self.settings.step_s / 2.0
        limit = self.settings.report_km + self.settings.margin_km
        if len(position) < 2:  # noqa: PLR2004 - a pair needs two objects
            empty = np.empty(0, dtype=np.int64)
            return empty, empty, np.empty(0), 0
        pairs = tree_pairs(position, velocity, half_step, limit)
        first, second = pairs[:, 0], pairs[:, 1]
        close, offset = straight_line(
            position[second] - position[first],
            velocity[second] - velocity[first],
            half_step,
            limit,
        )
        return first[close], second[close], offset[close], len(pairs)

    def _refine(self, first: Ints, second: Ints, step_time: float, offset: Floats) -> Approaches:
        """Exact closest approaches of candidate pairs; keeps those this step is responsible for."""
        found: list[tuple[int, int, float, float, float]] = []
        for a, b, guess in zip(first.tolist(), second.tolist(), offset.tolist(), strict=True):
            approach = self._closest_approach(a, b, step_time + guess, step_time)
            if approach is None:
                continue
            tca, miss, speed = approach
            mine = abs(tca - step_time) <= self.settings.step_s / 2.0 + SAME_APPROACH_S
            if mine and miss <= self.settings.report_km and 0.0 <= tca <= self.settings.horizon_s:
                found.append((a, b, tca, miss, speed))
        columns = list(zip(*found, strict=True)) or [()] * 5
        return Approaches(
            first=np.array(columns[0], dtype=np.int64),
            second=np.array(columns[1], dtype=np.int64),
            tca_s=np.array(columns[2], dtype=np.float64),
            miss_km=np.array(columns[3], dtype=np.float64),
            speed_kms=np.array(columns[4], dtype=np.float64),
        )

    def _closest_approach(
        self, a: int, b: int, guess: float, step_time: float
    ) -> tuple[float, float, float] | None:
        """(time, distance, relative speed) at the minimum in this step, None without one.

        The distance is smallest where f(t) = r.v crosses zero upwards. For objects passing each
        other, Newton's method with f' = v.v gets there in two or three evaluations. For objects
        flying together gravity dominates f', so the crossing is bracketed and bisected instead.
        """
        time_s = guess
        for _ in range(NEWTON_STEPS):
            state = self._relative(a, b, time_s)
            if state is None:
                return None
            f, distance, speed = state
            if speed < SLOW_KMS:
                return self._bisect(a, b, step_time)
            correction = -f / speed**2
            if abs(correction) < CONVERGED_S:
                return time_s, distance, speed
            time_s += correction
            if abs(time_s - step_time) > 2 * self.settings.step_s:
                return None  # the closest approach belongs to another step
        return None

    def _bisect(self, a: int, b: int, step_time: float) -> tuple[float, float, float] | None:
        reach = self.settings.step_s / 2.0 + SAME_APPROACH_S
        low, high = step_time - reach, step_time + reach
        at_low, at_high = self._relative(a, b, low), self._relative(a, b, high)
        if at_low is None or at_high is None or at_low[0] >= 0.0 or at_high[0] < 0.0:
            return None
        while high - low > CONVERGED_S:
            middle = (low + high) / 2.0
            state = self._relative(a, b, middle)
            if state is None:
                return None
            low, high = (middle, high) if state[0] < 0.0 else (low, middle)
        state = self._relative(a, b, high)
        return None if state is None else (high, state[1], state[2])

    def _relative(self, a: int, b: int, time_s: float) -> tuple[float, float, float] | None:
        """(r.v, distance, relative speed) at a time; None if SGP4 fails for either object."""
        fraction = self.start_fraction + time_s / SECONDS_PER_DAY
        error_a, (ax, ay, az), (au, av, aw) = self.satellites[a].sgp4(self.start_jd, fraction)
        error_b, (bx, by, bz), (bu, bv, bw) = self.satellites[b].sgp4(self.start_jd, fraction)
        if error_a or error_b:
            return None
        x, y, z, u, v, w = bx - ax, by - ay, bz - az, bu - au, bv - av, bw - aw
        return (
            x * u + y * v + z * w,
            (x * x + y * y + z * z) ** 0.5,
            (u * u + v * v + w * w) ** 0.5,
        )

    def _to_table(self, parts: list[Approaches]) -> pa.Table:
        if not parts:
            return CONJUNCTION_SCHEMA.empty_table()
        first = np.concatenate([p.first for p in parts])
        second = np.concatenate([p.second for p in parts])
        tca_s = np.concatenate([p.tca_s for p in parts])
        ids, epochs = self.catalog.norad_id, self.catalog.epoch_days
        swap = ids[first] > ids[second]
        primary, secondary = np.where(swap, second, first), np.where(swap, first, second)

        start_us = int(self.settings.start.timestamp() * 1_000_000)
        start_days = (self.settings.start - SGP4_EPOCH) / timedelta(days=1)
        tca_days = start_days + tca_s / SECONDS_PER_DAY
        columns = {
            "primary_id": ids[primary],
            "secondary_id": ids[secondary],
            "tca": pa.array(start_us + np.rint(tca_s * 1e6).astype(np.int64)).cast(
                CONJUNCTION_SCHEMA.field("tca").type
            ),
            "miss_km": np.concatenate([p.miss_km for p in parts]),
            "rel_speed_kms": np.concatenate([p.speed_kms for p in parts]),
            "primary_age_h": (tca_days - epochs[primary]) * 24.0,
            "secondary_age_h": (tca_days - epochs[secondary]) * 24.0,
        }
        return deduplicate([pa.table(columns, schema=CONJUNCTION_SCHEMA)])


def deduplicate(tables: Iterable[pa.Table]) -> pa.Table:
    """Merge results; an approach found by two neighbouring steps is kept once."""
    merged = pa.concat_tables([CONJUNCTION_SCHEMA.empty_table(), *tables]).sort_by(
        [("primary_id", "ascending"), ("secondary_id", "ascending"), ("tca", "ascending")]
    )
    if merged.num_rows == 0:
        return merged
    primary = merged.column("primary_id").to_numpy()
    secondary = merged.column("secondary_id").to_numpy()
    tca_us = merged.column("tca").cast(pa.int64()).to_numpy()
    new_pair = (np.diff(primary) != 0) | (np.diff(secondary) != 0)
    later = np.diff(tca_us) > SAME_APPROACH_S * 1e6
    return merged.filter(pa.array(np.concatenate([[True], new_pair | later])))
