"""Loads ten years of Kp and solar wind into QuestDB (FR-SW4).

- **Kp** from GFZ Potsdam, which produces the index: every 3 hours, definitive up to a few weeks
  ago and preliminary after that (`definitive`). Rows go to `kp_index` with the source `GFZ`.
- **Solar wind and Dst** from NASA's OMNI2: hourly means of the spacecraft at L1, moved to the
  front of the Earth's magnetic field. They go to their own table, `solar_wind_hourly`; OMNI
  follows a few weeks behind.

The files are kept in `data/space_weather/` and downloaded again only if they changed, so the load
can be repeated at any time; the `space_weather_history` flow does it every week.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from itertools import batched
from pathlib import Path

import httpx

from ingest.celestrak import USER_AGENT
from ingest.landing import atomic_write
from ingest.sources import SourceRefusedError, TransientError
from spaceweather.store import Store
from spaceweather.swpc import KP, PLASMA, Row

ROOT = Path("data/space_weather")
START = datetime(2016, 1, 1, tzinfo=UTC)
KP_URL = "https://kp.gfz.de/fileadmin/files_for_gfz_cms/Kp_ap_since_1932.txt"
OMNI_URL = "https://spdf.gsfc.nasa.gov/pub/data/omni/low_res_omni/omni2_{year}.dat"
ROWS_PER_WRITE = 20_000

KP_WORDS = 10
OMNI_WORDS = 55
# Our column: (word of the OMNI2 line counted from 1, fill value, possible range)
OMNI_COLUMNS: dict[str, tuple[int, float, tuple[float, float]]] = {
    "bt": (9, 999.9, (0.0, 200.0)),
    "bz_gsm": (17, 999.9, (-200.0, 200.0)),
    "temperature": (23, 9_999_999.0, PLASMA.limits["temperature"]),
    "density": (24, 999.9, PLASMA.limits["density"]),
    "speed": (25, 9_999.0, PLASMA.limits["speed"]),
    "dst": (41, 99_999.0, (-2_000.0, 500.0)),
}


class FileFormatError(ValueError):
    """A file does not have the documented layout; nothing of it is loaded."""


@dataclass(frozen=True)
class Parsed:
    table: str
    rows: list[Row]
    rejected: int


# ---------------------------------------------------------------- download


def download(http: httpx.Client, url: str, root: Path = ROOT) -> tuple[Path, bool]:
    """The local copy of `url` and whether it is new. Its file time is when the source wrote it."""
    path = root / url.rsplit("/", 1)[1]
    headers = {"User-Agent": USER_AGENT}
    if path.exists():
        written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        headers["If-Modified-Since"] = format_datetime(written, usegmt=True)
    try:
        response = http.get(url, headers=headers)
    except httpx.TransportError as exc:
        raise TransientError(f"no response for {url}: {exc}") from exc
    if response.status_code == httpx.codes.NOT_MODIFIED:
        return path, False
    if response.status_code != httpx.codes.OK:
        raise SourceRefusedError(httpx.URL(url).host, path.name, response.status_code, url)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, response.content)
    if modified := response.headers.get("Last-Modified"):
        seconds = parsedate_to_datetime(modified).timestamp()
        os.utime(path, (seconds, seconds))
    return path, True


# ---------------------------------------------------------------- parse


def parse_kp(text: str, start: datetime = START) -> Parsed:
    """`YYYY MM DD hh.h hh._m days days_m Kp ap D`, one line per 3 hours; -1 means missing."""
    low, high = KP.limits["kp"]
    rows: list[Row] = []
    rejected = 0
    for line in _lines(text):
        words = line.split()
        if len(words) != KP_WORDS:
            raise FileFormatError(f"Kp: {len(words)} words instead of {KP_WORDS}: {line!r}")
        ts = _time(words[:3], "%Y %m %d", hours=float(words[3]))
        kp = float(words[7])
        if ts < start or kp < 0:
            continue
        if not low <= kp <= high:
            rejected += 1
            continue
        row = {"ts": ts.isoformat(), "source": "GFZ", "kp": kp, "definitive": int(words[9]) > 0}
        rows.append(row)
    return Parsed("kp_index", rows, rejected)


def parse_omni(text: str) -> Parsed:
    """OMNI2 hourly lines. Hours that are still to come are in the file, with fill values."""
    rows: list[Row] = []
    rejected = 0
    for line in _lines(text):
        words = line.split()
        if len(words) != OMNI_WORDS:
            raise FileFormatError(f"OMNI2: {len(words)} words instead of {OMNI_WORDS}: {line!r}")
        values: Row = {}
        possible = True
        for column, (word, fill, (low, high)) in OMNI_COLUMNS.items():
            value = float(words[word - 1])
            values[column] = None if value == fill else value
            possible &= value == fill or low <= value <= high
        if all(value is None for value in values.values()):
            continue
        if not possible:
            rejected += 1
            continue
        ts = _time(words[:2], "%Y %j", hours=float(words[2]))
        rows.append({"ts": ts.isoformat(), "source": "OMNI"} | values)
    return Parsed("solar_wind_hourly", rows, rejected)


def _lines(text: str) -> Iterator[str]:
    return (line for line in text.splitlines() if line.strip() and not line.startswith("#"))


def _time(words: list[str], layout: str, hours: float) -> datetime:
    try:
        day = datetime.strptime(" ".join(words), layout).replace(tzinfo=UTC)
    except ValueError as exc:
        raise FileFormatError(f"date {' '.join(words)!r} cannot be read") from exc
    return day + timedelta(hours=hours)


# ---------------------------------------------------------------- load


def load(
    store: Store, http: httpx.Client, now: datetime, root: Path = ROOT
) -> Iterator[tuple[str, bool]]:
    """Download what changed and upsert it; yields one line of text per file and whether it worked.

    A source that does not answer is not asked again for its other files; the other source is.
    """
    store.create_tables()
    years = range(START.year, now.year + 1)
    unreachable: set[str] = set()
    for url in (KP_URL, *(OMNI_URL.format(year=year) for year in years)):
        host = httpx.URL(url).host
        if host in unreachable:
            continue
        try:
            path, new = download(http, url, root)
        except (TransientError, SourceRefusedError) as exc:
            unreachable.add(host)
            yield f"{host} skipped: {exc}", False
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        parsed = parse_kp(text) if url == KP_URL else parse_omni(text)
        published_at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        for rows in batched(parsed.rows, ROWS_PER_WRITE):
            store.write((parsed.table, row | {"published_at": published_at}) for row in rows)
        last = f", up to {parsed.rows[-1]['ts'][:13].replace('T', ' ')}h" if parsed.rows else ""
        refused = f", {parsed.rejected} rejected" if parsed.rejected else ""
        yield (
            f"{path.name:26s} {'new      ' if new else 'unchanged'} "
            f"{len(parsed.rows):6d} rows{refused}{last}",
            True,
        )


def summary(store: Store) -> Iterator[str]:
    """Storms per year, and the strongest one as a check against the history books."""
    table = store.table("kp_index")
    yield "3-hour periods with Kp 5 or more per year (GFZ):"
    years = store.query(
        f"SELECT year(ts) AS year, count() AS periods FROM {table} "
        "WHERE source = 'GFZ' AND kp > 4.5 GROUP BY year ORDER BY year"
    )
    yield "  " + ", ".join(f"{row['year']}: {row['periods']}" for row in years)
    strongest = store.query(
        f"SELECT ts, kp FROM {table} WHERE source = 'GFZ' ORDER BY kp DESC, ts LIMIT 3"
    )
    yield "strongest: " + ", ".join(
        f"{row['ts'][:13].replace('T', ' ')}h Kp {row['kp']:.2f}" for row in strongest
    )


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m spaceweather.history", description=__doc__).parse_args(
        argv
    )
    store = Store()
    complete = True
    try:
        with httpx.Client(timeout=120.0, follow_redirects=False) as http:
            for line, worked in load(store, http, datetime.now(UTC)):
                print(line, flush=True)
                complete &= worked
    except httpx.TransportError as exc:
        print(f"QuestDB: {exc}\nis the platform running? (make up)", file=sys.stderr)
        return 1
    except FileFormatError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    store.settle()
    print("\n".join(summary(store)))
    if not complete:
        print("not complete: run it again later, files that are here stay here", file=sys.stderr)
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
