"""The current space weather, and how complete and fast the stream is (`make space-weather`)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from spaceweather.gaps import coverage
from spaceweather.store import Store

MINUTES_PER_DAY = 1_440
SETTLED = "ts >= dateadd('m', -1445, now()) AND ts < dateadd('m', -5, now())"  # a day, 5 min ago
STORM_KP = 5
STRONGEST_KP = 9
LONG_GAP = 5  # minutes
SHOWN_GAPS = 5


def storm_level(kp: float) -> str:
    """NOAA G-scale. Kp comes in thirds: G1 starts at 5- (4.67), and 9- (8.67) is still G4."""
    level = 5 if kp >= STRONGEST_KP else min(round(kp), STRONGEST_KP - 1) - STORM_KP + 1
    return f"G{level} storm" if level > 0 else "no storm"


def _age(ts: str, now: datetime) -> str:
    minutes = (now - datetime.fromisoformat(ts)).total_seconds() / 60
    return f"{minutes:.0f} min ago" if minutes < 120 else f"{minutes / 60:.0f} h ago"  # noqa: PLR2004


def _number(value: Any, digits: int = 0) -> str:
    return "?" if value is None else f"{value:.{digits}f}"


def current(store: Store, now: datetime) -> list[str]:
    lines = []
    active = "WHERE active ORDER BY ts DESC LIMIT 1"
    for row in store.query(f"SELECT * FROM {store.table('solar_wind_plasma')} {active}"):
        lines.append(
            f"solar wind   {_number(row['speed'])} km/s, {_number(row['density'], 1)} protons/cm3, "
            f"{_number(row['temperature'])} K ({row['source']}, {_age(row['ts'], now)})"
        )
    for row in store.query(f"SELECT * FROM {store.table('solar_wind_mag')} {active}"):
        lines.append(
            f"mag. field   {_number(row['bt'], 1)} nT, Bz {_number(row['bz_gsm'], 1)} nT "
            f"({row['source']}, {_age(row['ts'], now)})"
        )
    for row in store.query(f"SELECT * FROM {store.table('kp_index')} ORDER BY ts DESC LIMIT 1"):
        lines.append(
            f"Kp           {row['kp']:.2f}, {storm_level(row['kp'])} "
            f"(3 hours from {row['ts'][11:16]} UTC)"
        )
    for row in store.query(f"SELECT * FROM {store.table('sw_alerts')} ORDER BY ts DESC LIMIT 3"):
        lines.append(f"alert        {row['ts'][:16].replace('T', ' ')} {headline(row['message'])}")
    return lines


def headline(message: str) -> str:
    """The line of an alert that says what it is about."""
    for line in message.splitlines():
        if line.startswith(("ALERT", "WARNING", "WATCH", "SUMMARY", "EXTENDED", "CANCEL", "CONT")):
            return line.strip()
    return message.splitlines()[0] if message else "?"


def health(store: Store) -> list[str]:
    lines = []
    for name in ("solar_wind_plasma", "solar_wind_mag"):
        table = store.table(name)
        minutes = "count_distinct(timestamp_floor('m', ts)) AS minutes"
        [total] = store.query(f"SELECT {minutes} FROM {table} WHERE {SETTLED}")
        sources = store.query(
            f"SELECT source, {minutes} FROM {table} WHERE {SETTLED} GROUP BY source ORDER BY source"
        )
        parts = ", ".join(f"{row['source']} {_share(row['minutes'])}" for row in sources)
        lines.append(f"{name:18s} {_share(total['minutes'])} of 24 h ({parts or 'no rows'})")
        [delay] = store.query(
            "SELECT approx_percentile(datediff('s', published_at, stored_at), 0.5) AS p50, "
            "approx_percentile(datediff('s', published_at, stored_at), 0.95) AS p95 "
            f"FROM {table} WHERE {SETTLED}"
        )
        lines.append(
            f"{'':18s} from SWPC to QuestDB: {_number(delay['p50'])} s for half of the rows, "
            f"{_number(delay['p95'])} s for 95%"
        )
    return lines


def past_week(store: Store, now: datetime) -> list[str]:
    """Share of minutes per day, and the gaps worth knowing about."""
    lines = []
    for name in ("solar_wind_plasma", "solar_wind_mag"):
        found = coverage(store, name, now)
        days = ", ".join(f"{day:%m-%d} {share:.1%}" for day, share in found.days.items())
        lines.append(f"{name:18s} {days or 'no rows'}")
        long = sorted(
            (gap for gap in found.gaps if gap.minutes >= LONG_GAP), key=lambda gap: -gap.minutes
        )
        lines += [
            f"{'':18s} gap {gap.start:%m-%d %H:%M} to {gap.end:%m-%d %H:%M} ({gap.minutes} min)"
            for gap in long[:SHOWN_GAPS]
        ]
    return lines


def _share(minutes: int) -> str:
    return f"{minutes / MINUTES_PER_DAY:.1%}"


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m spaceweather.status", description=__doc__).parse_args(
        argv
    )
    store = Store()
    try:
        now = datetime.now(UTC)
        week = past_week(store, now)
        lines = [*current(store, now), "", *health(store), "", "last 7 days:", *week]
    except (httpx.TransportError, RuntimeError) as exc:
        print(f"{exc}\nis the platform running? (make up)", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
