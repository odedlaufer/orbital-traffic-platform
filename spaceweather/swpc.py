"""The NOAA SWPC products we read, and how their rows are checked (FR-SW1, DQ-12).

Each product is one JSON file that SWPC rewrites every minute or so. The solar wind files hold the
last 24 hours of every spacecraft at L1; `active` marks the one that SWPC itself uses.

A row is rejected if a value is impossible. A row without any value is skipped: the spacecraft sent
nothing that minute, which the gap detector reports.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

BASE_URL = "https://services.swpc.noaa.gov"
CLOCK_TOLERANCE = timedelta(minutes=5)

type Row = dict[str, Any]
type Range = tuple[float, float]


class FormatError(ValueError):
    """The file is not laid out as expected: a whole product changed, not one bad row."""


@dataclass(frozen=True)
class Product:
    name: str  # also the last part of the NATS subject
    path: str
    table: str
    time: str
    source: str | None  # field with the origin of the row; None: always SWPC
    values: Mapping[str, str]  # our column -> their field
    flags: Mapping[str, str] = field(default_factory=dict)  # copied, but not a measurement
    limits: Mapping[str, Range] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"{BASE_URL}/{self.path}"


_WIND_FLAGS = {"active": "active", "quality": "overall_quality"}
_FIELD_NT: Range = (-200.0, 200.0)  # the strongest fields measured at L1 stay below 100 nT

PLASMA = Product(
    name="solar_wind.plasma",
    path="json/rtsw/rtsw_wind_1m.json",
    table="solar_wind_plasma",
    time="time_tag",
    source="source",
    values={
        "speed": "proton_speed",
        "density": "proton_density",
        "temperature": "proton_temperature",
    },
    flags=_WIND_FLAGS,
    limits={"speed": (200.0, 2000.0), "density": (0.0, 1e4), "temperature": (0.0, 1e8)},
)
MAG = Product(
    name="solar_wind.mag",
    path="json/rtsw/rtsw_mag_1m.json",
    table="solar_wind_mag",
    time="time_tag",
    source="source",
    values={"bt": "bt", "bx_gsm": "bx_gsm", "by_gsm": "by_gsm", "bz_gsm": "bz_gsm"},
    flags=_WIND_FLAGS,
    limits={
        "bt": (0.0, _FIELD_NT[1]),
        "bx_gsm": _FIELD_NT,
        "by_gsm": _FIELD_NT,
        "bz_gsm": _FIELD_NT,
    },
)
KP = Product(
    name="kp",
    path="products/noaa-planetary-k-index.json",
    table="kp_index",
    time="time_tag",
    source=None,
    values={"kp": "Kp"},
    flags={"stations": "station_count"},
    limits={"kp": (0.0, 9.0)},
)
ALERTS = Product(
    name="alerts",
    path="products/alerts.json",
    table="sw_alerts",
    time="issue_datetime",
    source="product_id",
    values={"message": "message"},
)
PRODUCTS = (PLASMA, MAG, KP, ALERTS)


@dataclass(frozen=True)
class Rejected:
    reason: str
    record: Row


@dataclass(frozen=True)
class Parsed:
    rows: list[Row]
    rejected: list[Rejected]
    empty: int


def parse_time(text: str) -> datetime:
    """SWPC writes UTC without saying so, with a `T` or a space."""
    moment = datetime.fromisoformat(text)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def parse(product: Product, body: bytes, now: datetime) -> Parsed:
    """Rows of one file as `ts`, `source`, values and flags, oldest first."""
    try:
        records = json.loads(body)
    except ValueError as exc:
        raise FormatError(f"{product.name}: not JSON: {exc}") from exc
    if not isinstance(records, list):
        raise FormatError(f"{product.name}: expected a list, got {type(records).__name__}")
    expected = {product.time, *product.values.values(), *product.flags.values()}
    expected |= {product.source} if product.source else set()

    rows: list[Row] = []
    rejected: list[Rejected] = []
    empty = 0
    for record in records:
        missing = expected - set(record) if isinstance(record, dict) else expected
        if missing:
            raise FormatError(f"{product.name}: fields missing: {', '.join(sorted(missing))}")
        values = {column: record[theirs] for column, theirs in product.values.items()}
        if all(value is None for value in values.values()):
            empty += 1
            continue
        try:
            ts = _checked_time(record[product.time], now)
            _check_values(product, values)
        except ValueError as exc:
            rejected.append(Rejected(str(exc), record))
            continue
        source = record[product.source] if product.source else "SWPC"
        flags = {column: record[theirs] for column, theirs in product.flags.items()}
        rows.append({"ts": ts.isoformat(), "source": source, **values, **flags})
    rows.sort(key=lambda row: str(row["ts"]))
    return Parsed(rows, rejected, empty)


def _checked_time(text: Any, now: datetime) -> datetime:
    try:
        moment = parse_time(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"time {text!r} cannot be read") from exc
    if moment > now + CLOCK_TOLERANCE:
        raise ValueError(f"time {text} is in the future")
    return moment


def _check_values(product: Product, values: Row) -> None:
    for column, value in values.items():
        if value is None:
            continue
        if column not in product.limits:
            values[column] = str(value).strip().replace("\r\n", "\n")
            continue
        low, high = product.limits[column]
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{column} {value!r} is not a number")
        if not low <= value <= high:
            raise ValueError(f"{column} {value:g} is outside {low:g} to {high:g}")
        values[column] = float(value)
