"""Space weather tables in QuestDB (FR-SW2).

Every table has `DEDUP UPSERT KEYS` on the time and the origin of a row: writing a row again
replaces it, so messages can safely be delivered more than once and corrections win.

Plasma and magnetic field are two tables and not one as in the PRD. They arrive separately, and an
upsert replaces the whole row: the second to arrive would erase the first. Queries join them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict
from questdb import Sender

from spaceweather.swpc import Row

_WRITTEN = "published_at TIMESTAMP, stored_at TIMESTAMP"
_WIND = f"active BOOLEAN, quality INT, {_WRITTEN}"
SCHEMA: Mapping[str, tuple[str, str]] = {  # columns after ts and source, partition size
    "solar_wind_plasma": (f"speed DOUBLE, density DOUBLE, temperature DOUBLE, {_WIND}", "MONTH"),
    "solar_wind_mag": (
        f"bt DOUBLE, bx_gsm DOUBLE, by_gsm DOUBLE, bz_gsm DOUBLE, {_WIND}",
        "MONTH",
    ),
    "solar_wind_hourly": (
        "speed DOUBLE, density DOUBLE, temperature DOUBLE, bt DOUBLE, bz_gsm DOUBLE, dst DOUBLE, "
        f"{_WRITTEN}",
        "YEAR",
    ),
    "kp_index": (f"kp DOUBLE, stations INT, definitive BOOLEAN, {_WRITTEN}", "YEAR"),
    "sw_alerts": (f"message VARCHAR, {_WRITTEN}", "YEAR"),
}


class QuestDBSettings(BaseSettings):
    """QuestDB connection (env prefix `QUESTDB_`)."""

    model_config = SettingsConfigDict(
        env_prefix="QUESTDB_", env_file=".env", extra="ignore", frozen=True
    )

    url: str = "http://127.0.0.1:9000"


class Store:
    def __init__(self, settings: QuestDBSettings | None = None, *, table_prefix: str = "") -> None:
        self.url = httpx.URL((settings or QuestDBSettings()).url)
        self.table_prefix = table_prefix  # tests write to their own tables
        self.http = httpx.Client()  # a new client takes about 27 ms, a query 0.5 ms

    def table(self, name: str) -> str:
        return f"{self.table_prefix}{name}"

    def query(self, sql: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
        """Run one statement; rows as dicts (timestamps as ISO text)."""
        response = self.http.get(self.url.join("/exec"), params={"query": sql}, timeout=timeout)
        body = response.json()
        if "error" in body:
            raise RuntimeError(f"QuestDB: {body['error']} in: {sql}")
        names = [column["name"] for column in body.get("columns", [])]
        return [dict(zip(names, row, strict=True)) for row in body.get("dataset", [])]

    def create_tables(self) -> None:
        """Create the tables, or add the columns that an older version did not have."""
        for name, (columns, partition) in SCHEMA.items():
            self.query(
                f"CREATE TABLE IF NOT EXISTS {self.table(name)} "
                f"(ts TIMESTAMP, source SYMBOL, {columns}) TIMESTAMP(ts) "
                f"PARTITION BY {partition} WAL DEDUP UPSERT KEYS(ts, source)"
            )
            found = self.query(f"SHOW COLUMNS FROM {self.table(name)}")
            existing = {row["column"] for row in found}
            for column in columns.split(", "):
                if column.split()[0] not in existing:
                    self.query(f"ALTER TABLE {self.table(name)} ADD COLUMN IF NOT EXISTS {column}")

    def settle(self) -> None:
        """Wait until everything written so far is visible to queries."""
        for name in SCHEMA:
            self.query(f"SELECT wait_wal_table('{self.table(name)}')")

    def write(self, rows: Iterable[tuple[str, Row]]) -> None:
        """Upsert (table, row) pairs; returns once QuestDB has them on disk."""
        stored_at = datetime.now(UTC)
        address = f"http::addr={self.url.host}:{self.url.port or 9000};auto_flush=off;"
        with Sender.from_conf(address) as sender:
            for name, row in rows:
                values = {k: v for k, v in row.items() if k not in {"ts", "source", "published_at"}}
                times = {
                    "published_at": datetime.fromisoformat(row["published_at"]),
                    "stored_at": stored_at,
                }
                sender.row(
                    self.table(name),
                    symbols={"source": row["source"]},
                    columns=values | times,
                    at=datetime.fromisoformat(row["ts"]),
                )
            sender.flush()
