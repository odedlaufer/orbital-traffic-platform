"""The newest space weather, read from QuestDB on every request (ADR-0015)."""

from __future__ import annotations

from typing import Any

from spaceweather.status import headline, storm_level
from spaceweather.store import Store

TIMEOUT_S = 2.0
ALERTS = 3


def latest(store: Store) -> dict[str, Any]:
    """Newest solar wind, magnetic field, Kp and alerts; None where a table has no row yet."""

    def newest(table: str, where: str = "", limit: int = 1) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM {store.table(table)} {where} ORDER BY ts DESC LIMIT {limit}"
        return store.query(sql, timeout=TIMEOUT_S)

    plasma = newest("solar_wind_plasma", "WHERE active")
    field = newest("solar_wind_mag", "WHERE active")
    kp = newest("kp_index")
    alerts = newest("sw_alerts", limit=ALERTS)
    return {
        "solar_wind": plasma[0] if plasma else None,
        "magnetic_field": field[0] if field else None,
        "kp": {**kp[0], "storm_level": storm_level(kp[0]["kp"])} if kp else None,
        "alerts": [{"ts": a["ts"], "headline": headline(a["message"])} for a in alerts],
    }
