"""Reference positions that the Rust propagator must reproduce (`make globe-fixture`).

Orbits of every kind go through the API's own `position()` (`Catalog.from_table`, python-sgp4 in the
improved mode with WGS-72, and its rules for refusing a position). The Earth-fixed reference is
Skyfield's ITRS position.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
from skyfield.api import EarthSatellite
from skyfield.framelib import itrs

from api.positions import TIMESCALE, NoPositionError, down_times, position
from api.state import epochs as epoch_column
from screening.engine import Catalog

OUTPUT = Path(__file__).parent / "propagate" / "tests" / "fixture.json"
EPOCH = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
OFFSETS_H = (-24.0, 0.0, 0.25, 7.5, 72.0, 168.0, 312.0, 340.0)  # the last is beyond 14 days
KINDS: dict[str, dict[str, tuple[float, float]]] = {  # ranges: mean motion, eccentricity, ...
    "low": {"mean_motion": (14.8, 15.9), "eccentricity": (0.0001, 0.01), "inclination": (40, 75)},
    "sun-synchronous": {
        "mean_motion": (14.2, 15.2), "eccentricity": (0.0001, 0.002), "inclination": (97, 99)
    },
    "decaying": {
        "mean_motion": (15.95, 16.4), "eccentricity": (0.0005, 0.005), "inclination": (50, 98),
        "bstar": (0.005, 0.3),
    },
    "gps": {"mean_motion": (2.0, 2.01), "eccentricity": (0.001, 0.02), "inclination": (54, 56)},
    "geostationary": {
        "mean_motion": (1.0025, 1.0029), "eccentricity": (0.0001, 0.001), "inclination": (0, 5)
    },
    "molniya": {"mean_motion": (2.0, 2.01), "eccentricity": (0.68, 0.74), "inclination": (62, 65)},
    "transfer": {"mean_motion": (2.2, 2.6), "eccentricity": (0.70, 0.74), "inclination": (6, 28)},
}  # fmt: skip
PER_KIND = 40


def elements(seed: int = 16) -> pa.Table:
    rng = np.random.default_rng(seed)
    rows: list[dict[str, Any]] = []
    for kind, ranges in KINDS.items():
        for _ in range(PER_KIND):
            row: dict[str, Any] = {name: float(rng.uniform(*span)) for name, span in ranges.items()}
            row.setdefault("bstar", float(rng.uniform(1e-5, 5e-4)))
            row |= {
                name: float(rng.uniform(0, 360)) for name in ("raan", "arg_perigee", "mean_anomaly")
            }
            row |= {
                "norad_id": len(rows) + 1,
                "kind": kind,
                "epoch": EPOCH - timedelta(hours=float(rng.uniform(0, 48))),
            }
            rows.append(row)
    special = {"norad_id": pa.int64(), "kind": pa.string(), "epoch": pa.timestamp("us", tz="UTC")}
    fields: list[pa.Field[Any]] = [
        pa.field(name, special.get(name, pa.float64())) for name in rows[0]
    ]
    return pa.Table.from_pylist(rows).cast(pa.schema(fields))


def reference() -> dict[str, Any]:
    table = elements()
    satellites = Catalog.from_table(table).satellites()
    epochs = epoch_column(table)
    downs = down_times(satellites, epochs)
    times = [EPOCH + timedelta(hours=h) for h in OFFSETS_H]
    teme: list[list[float | None]] = []
    fixed: list[list[float | None]] = []
    for when in times:
        moment = TIMESCALE.from_datetime(when)
        row_teme: list[float | None] = []
        row_fixed: list[float | None] = []
        for satellite, epoch, down in zip(satellites, epochs, downs, strict=True):
            try:
                where = position(satellite, epoch, when, down)
            except NoPositionError:
                row_teme += [None] * 3
                row_fixed += [None] * 3
                continue
            row_teme += list(where.position_km)
            at = EarthSatellite.from_satrec(satellite, TIMESCALE).at(moment)
            row_fixed += [float(x) for x in at.frame_xyz(itrs).km]
        teme.append(row_teme)
        fixed.append(row_fixed)
    return {
        "columns": {
            "epoch_unix_s": [e.timestamp() for e in epochs],
            "down_unix_s": [None if d is None else d.timestamp() for d in downs],
            **{n: table.column(n).to_pylist() for n in
               ("mean_motion", "eccentricity", "inclination", "raan", "arg_perigee",
                "mean_anomaly", "bstar")},
        },
        "kinds": table.column("kind").to_pylist(),
        "times_unix_s": [t.timestamp() for t in times],
        "ut1_minus_utc_s": [float(TIMESCALE.from_datetime(t).dut1) for t in times],
        "teme_km": teme,
        "fixed_km": fixed,
    }  # fmt: skip


def render(data: dict[str, Any]) -> str:
    return json.dumps(data, separators=(",", ":")) + "\n"


def main() -> int:
    OUTPUT.write_text(render(reference()))
    print(f"written to {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
