"""Labels every approach with the kind of its two objects (ADR-0011).

Satellites of one constellation steer to keep their distance from each other. SGP4 does not know
that, so passes between them are kept in the results but not counted or listed with the others.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from analytics.population import SQL_DIR as ANALYTICS_SQL
from ingest.satcat import ACTIVE_STATUS_CODES
from screening.engine import CONJUNCTION_SCHEMA

SQL_DIR = Path(__file__).with_name("sql")
_LABELS: list[pa.Field[Any]] = [
    pa.field("pair_kind", pa.string(), nullable=False),
    pa.field("constellation", pa.string()),  # set if both satellites keep station in it
]
LABELLED_SCHEMA = pa.schema([*CONJUNCTION_SCHEMA, *_LABELS])


def label_pairs(conjunctions: pa.Table, satcat: pa.Table) -> pa.Table:
    """`conjunctions` with `pair_kind` and `constellation`."""
    with duckdb.connect() as con:
        con.register("conjunctions", conjunctions)
        con.register("satcat", satcat)
        names = (ANALYTICS_SQL / "constellation_names.sql").read_text()
        con.register("constellation_names", con.sql(names).to_arrow_table())
        labelled: pa.Table = con.sql(
            (SQL_DIR / "pair_labels.sql").read_text(),
            params={"active_codes": sorted(ACTIVE_STATUS_CODES)},
        ).to_arrow_table()
    return labelled.cast(LABELLED_SCHEMA)
