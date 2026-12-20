"""Where the screening tables live in the lake, shared with the alerts without importing Ray."""

from __future__ import annotations


def table_path(table: str, gp_snapshot: str) -> str:
    """`gold/{table}/catalog={snapshot}/data.parquet`, one partition per screened catalog."""
    return f"gold/{table}/catalog={gp_snapshot}/data.parquet"
