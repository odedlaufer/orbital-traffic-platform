"""What the API serves from lakeFS: one commit, loaded at once and kept in memory (ADR-0015)."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from typing import Any

import lakefs
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from sgp4.api import Satrec

from analytics.population import AnalyticsError, Inputs, read_inputs
from api.positions import TIMESCALE, down_times
from ingest.lake import get_object
from screening.engine import Catalog

CONJUNCTIONS_PREFIX = "gold/conjunctions/"
SUMMARY_PREFIX = "gold/catalog_summary/"
POPULATION_PREFIX = "gold/population_daily/"
CONSTELLATION = "within "  # pair kinds of passes between satellites of one constellation


class NotInLakeError(LookupError):
    """The lake has no such data yet, for example before the first screening."""


def _newest(ref: lakefs.Reference, prefix: str) -> str | None:
    """The newest `data.parquet` below `prefix`; partition names sort by time."""
    paths = [o.path for o in ref.objects(prefix=prefix) if o.path.endswith("/data.parquet")]
    return max(paths, default=None)


def _partition(path: str) -> str:
    """`catalog=20261215T101839Z` or `day=2026-12-15` in `path` -> the value."""
    return path.rsplit("/", 2)[-2].split("=", 1)[1]


def _read(ref: lakefs.Reference, path: str) -> pa.Table:
    table: pa.Table = pq.read_table(io.BytesIO(get_object(ref, path)), partitioning=None)
    return table


@dataclass(frozen=True)
class Approaches:
    """The latest screening, ordered by time of closest approach."""

    catalog: str  # the catalog snapshot that was screened
    run_id: str
    table: pa.Table
    tca_us: npt.NDArray[np.int64]
    miss_km: npt.NDArray[np.float64]
    primary_id: npt.NDArray[np.int64]
    secondary_id: npt.NDArray[np.int64]
    constellation: npt.NDArray[np.bool_]

    @classmethod
    def from_table(cls, catalog: str, table: pa.Table) -> Approaches:
        ordered = table.sort_by([("tca", "ascending"), ("primary_id", "ascending")])
        run_ids = pc.unique(ordered.column("run_id")).to_pylist() if ordered.num_rows else [""]
        within = pc.starts_with(ordered.column("pair_kind"), CONSTELLATION)
        return cls(
            catalog=catalog,
            run_id=str(run_ids[0]),
            table=ordered,
            tca_us=ordered.column("tca").cast(pa.int64()).to_numpy(),
            miss_km=ordered.column("miss_km").to_numpy(),
            primary_id=ordered.column("primary_id").to_numpy(),
            secondary_id=ordered.column("secondary_id").to_numpy(),
            constellation=np.asarray(within.to_numpy(zero_copy_only=False), dtype=np.bool_),
        )

    def select(
        self,
        *,
        start: datetime | None,
        end: datetime | None,
        max_km: float,
        kind: str | None,
        object_id: int | None,
        constellations: bool,
    ) -> npt.NDArray[np.int64]:
        """Row numbers of the approaches that match, in time order."""
        lo = 0 if start is None else int(np.searchsorted(self.tca_us, _us(start), "left"))
        hi = (
            len(self.tca_us)
            if end is None
            else int(np.searchsorted(self.tca_us, _us(end), "right"))
        )
        keep = self.miss_km[lo:hi] <= max_km
        if not constellations:
            keep &= ~self.constellation[lo:hi]
        if kind is not None:
            kinds = self.table.column("pair_kind").slice(lo, hi - lo)
            keep &= np.asarray(
                pc.equal(kinds, pa.scalar(kind)).to_numpy(zero_copy_only=False), np.bool_
            )
        if object_id is not None:
            keep &= (self.primary_id[lo:hi] == object_id) | (self.secondary_id[lo:hi] == object_id)
        rows: npt.NDArray[np.int64] = np.flatnonzero(keep).astype(np.int64) + lo
        return rows

    def kinds(self) -> list[str]:
        return sorted(str(k) for k in pc.unique(self.table.column("pair_kind")).to_pylist())


def epochs(elements: pa.Table) -> list[datetime]:
    """The `epoch` column as aware datetimes; the column has no nulls (DQ checks)."""
    values = elements.column("epoch").to_pylist()
    if any(value is None for value in values):
        raise ValueError("element set without an epoch")
    return [value for value in values if value is not None]


def _us(when: datetime) -> int:
    return round(when.timestamp() * 1_000_000)


@dataclass(frozen=True)
class Population:
    day: date
    summary: dict[str, Any]
    breakdown: list[dict[str, Any]]  # objects by regime and type


@dataclass
class LakeState:
    commit_id: str
    inputs: Inputs
    approaches: Approaches | None
    population: Population | None
    loaded_at: datetime
    _rows: dict[int, int] = field(init=False, repr=False)
    _satcat: dict[int, dict[str, Any]] = field(init=False, repr=False)
    _satellites: list[Satrec] = field(init=False, repr=False)
    _down: list[datetime | None] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        ids = self.inputs.elements.column("norad_id").to_numpy()
        self._rows = {int(n): i for i, n in enumerate(ids)}
        satcat = self.inputs.satcat
        numbers = satcat.column("norad_id").to_numpy()
        self._satcat = {int(n): row for n, row in zip(numbers, satcat.to_pylist(), strict=True)}
        self._satellites = Catalog.from_table(self.inputs.elements).satellites()
        self._down = down_times(self._satellites, epochs(self.inputs.elements))

    def elements(self, norad_id: int) -> dict[str, Any] | None:
        row = self._rows.get(norad_id)
        return None if row is None else self.inputs.elements.slice(row, 1).to_pylist()[0]

    def satcat(self, norad_id: int) -> dict[str, Any] | None:
        return self._satcat.get(norad_id)

    def name(self, norad_id: int) -> str:
        known = self._satcat.get(norad_id)
        if known and known.get("object_name"):
            return str(known["object_name"])
        elements = self.elements(norad_id)
        return str(elements["object_name"]) if elements and elements["object_name"] else ""

    def satellite(self, norad_id: int) -> Satrec | None:
        """The SGP4 record of the object's element set."""
        row = self._rows.get(norad_id)
        return None if row is None else self._satellites[row]

    def down(self, norad_id: int) -> datetime | None:
        """When the object came down (`api.positions.down_times`), or None."""
        row = self._rows.get(norad_id)
        return None if row is None else self._down[row]

    @property
    def down_times(self) -> list[datetime | None]:
        """For every row of `inputs.elements`."""
        return self._down

    @property
    def objects(self) -> int:
        return len(self._rows)

    @cached_property
    def globe_catalog(self) -> bytes:
        """The element sets as columns for the propagator in the browser (ADR-0016), as JSON."""
        elements = self.inputs.elements
        ids = [int(n) for n in elements.column("norad_id").to_numpy()]
        types = [(self._satcat.get(n) or {}).get("object_type") or "UNK" for n in ids]
        columns = {
            name: elements.column(name).to_pylist()
            for name in ("mean_motion", "eccentricity", "inclination", "raan", "arg_perigee",
                         "mean_anomaly", "bstar")
        }  # fmt: skip
        body = {
            "commit": self.commit_id,
            "catalog": self.inputs.gp_snapshot,
            "ut1_minus_utc_s": float(TIMESCALE.from_datetime(self.loaded_at).dut1),
            "norad_id": ids,
            "object_type": types,
            "epoch_unix_s": [e.timestamp() for e in epochs(elements)],
            "down_unix_s": [None if d is None else d.timestamp() for d in self._down],
            **columns,
        }
        return json.dumps(body, separators=(",", ":")).encode()


def load_state(ref: lakefs.Reference, commit_id: str, now: datetime) -> LakeState:
    """Everything the API serves, from one commit. Raises NotInLakeError without a catalog."""
    try:
        inputs = read_inputs(ref, commit_id)
    except AnalyticsError as exc:
        raise NotInLakeError(str(exc)) from exc
    return LakeState(commit_id, inputs, _approaches(ref), _population(ref), now)


def _approaches(ref: lakefs.Reference) -> Approaches | None:
    path = _newest(ref, CONJUNCTIONS_PREFIX)
    return None if path is None else Approaches.from_table(_partition(path), _read(ref, path))


def _population(ref: lakefs.Reference) -> Population | None:
    path = _newest(ref, SUMMARY_PREFIX)
    if path is None:
        return None
    day = _partition(path)
    [summary] = _read(ref, path).to_pylist()
    rows = _read(ref, f"{POPULATION_PREFIX}day={day}/data.parquet")
    grouped = rows.group_by(["regime", "object_type"]).aggregate(
        [("objects", "sum"), ("active_payloads", "sum")]
    )
    breakdown = sorted(
        (
            {
                "regime": r["regime"],
                "object_type": r["object_type"],
                "objects": int(r["objects_sum"]),
                "active_payloads": int(r["active_payloads_sum"]),
            }
            for r in grouped.to_pylist()
        ),
        key=lambda r: (-r["objects"], r["regime"], r["object_type"]),
    )
    return Population(date.fromisoformat(day), summary, breakdown)
