"""Geomagnetic storms as intervals (FR-SW5).

A storm is a run of 3-hour periods with Kp 5- (4.67) or more, NOAA's level G1. Runs that are no
more than a day apart count as one storm, because the upper atmosphere has not calmed down between
them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from spaceweather.status import storm_level
from spaceweather.store import Store

PERIOD = timedelta(hours=3)
STORM_KP = 4.5  # Kp comes in thirds: between 4+ (4.33) and 5- (4.67)
CALM_BREAK = timedelta(hours=24)


@dataclass(frozen=True)
class KpValue:
    ts: datetime  # start of the 3 hours
    kp: float


@dataclass(frozen=True)
class Storm:
    start: datetime
    end: datetime  # end of the last period at storm level
    max_kp: float

    @property
    def level(self) -> str:
        """G1 to G5, from the strongest period."""
        return storm_level(self.max_kp).split()[0]


def read_kp(store: Store, start: datetime, end: datetime) -> list[KpValue]:
    """Kp from GFZ, the institute that defines it, in [start, end)."""
    rows = store.query(
        f"SELECT ts, kp FROM {store.table('kp_index')} WHERE source = 'GFZ' "
        f"AND ts >= '{start:%Y-%m-%dT%H:%M:%S}.000000Z' AND ts < '{end:%Y-%m-%dT%H:%M:%S}.000000Z' "
        "ORDER BY ts"
    )
    return [KpValue(datetime.fromisoformat(row["ts"]), row["kp"]) for row in rows]


def find_storms(values: Sequence[KpValue]) -> list[Storm]:
    storms: list[Storm] = []
    for value in values:
        if value.kp < STORM_KP:
            continue
        end = value.ts + PERIOD
        if storms and value.ts - storms[-1].end <= CALM_BREAK:
            last = storms[-1]
            storms[-1] = Storm(last.start, end, max(last.max_kp, value.kp))
        else:
            storms.append(Storm(value.ts, end, value.kp))
    return storms
