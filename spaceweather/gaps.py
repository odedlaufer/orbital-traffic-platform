"""Finds missing minutes in the live solar wind (FR-SW3).

A minute counts as present if any spacecraft delivered it. Gaps of up to 24 hours close by
themselves, because the poller reads the last 24 hours with every request. What stays open after
that can only be covered by the hourly archive (`spaceweather.history`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from spaceweather.store import Store

MINUTE = timedelta(minutes=1)
SETTLING = timedelta(minutes=5)  # the newest minutes are still on their way


@dataclass(frozen=True)
class Gap:
    start: datetime  # first missing minute
    minutes: int

    @property
    def end(self) -> datetime:
        """Last missing minute."""
        return self.start + (self.minutes - 1) * MINUTE


@dataclass(frozen=True)
class Coverage:
    """How much of a period is there, per day and in total."""

    days: dict[date, float]
    gaps: list[Gap]


def find_gaps(present: Iterable[datetime], start: datetime, end: datetime) -> list[Gap]:
    """Runs of missing minutes in [start, end); `present` holds full minutes in any order."""
    gaps = []
    expected = start
    for minute in sorted({m for m in present if start <= m < end}):
        if minute > expected:
            gaps.append(Gap(expected, (minute - expected) // MINUTE))
        expected = minute + MINUTE
    if expected < end:
        gaps.append(Gap(expected, (end - expected) // MINUTE))
    return gaps


def measure(present: Iterable[datetime], start: datetime, end: datetime) -> Coverage:
    gaps = find_gaps(present, start, end)
    missing: dict[date, int] = {}
    for gap in gaps:
        for number in range(gap.minutes):
            day = (gap.start + number * MINUTE).date()
            missing[day] = missing.get(day, 0) + 1
    days = {}
    day_start = start
    while day_start < end:
        midnight = datetime.combine(day_start.date(), datetime.min.time(), UTC) + timedelta(days=1)
        expected = (min(midnight, end) - day_start) // MINUTE
        days[day_start.date()] = 1 - missing.get(day_start.date(), 0) / expected
        day_start = midnight
    return Coverage(days, gaps)


def coverage(store: Store, table: str, now: datetime, days: int = 7) -> Coverage:
    """Coverage of a live table over the last `days`, from its first row on."""
    rows = store.query(
        f"SELECT DISTINCT timestamp_floor('m', ts) AS minute FROM {store.table(table)} "
        f"WHERE ts >= dateadd('d', -{days}, '{now:%Y-%m-%dT%H:%M:%S.000000Z}')"
    )
    present = [datetime.fromisoformat(row["minute"]) for row in rows]
    if not present:
        return Coverage({}, [])
    end = now.replace(second=0, microsecond=0) - SETTLING
    return measure(present, min(present), end)
