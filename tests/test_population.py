"""Population SQL models (FR-AN1) on a small hand-made catalog."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pyarrow as pa
import pytest

from analytics.population import (
    GROWTH,
    SUMMARY,
    AnalyticsError,
    Inputs,
    check,
    compute,
    latest_elements,
    table_path,
)
from ingest.omm import parse_omm
from tests.factories import omm_record
from tests.test_history import obj, satcat
from validate.physics import validate_physics

TAKEN = datetime(2026, 12, 15, 8, 1, tzinfo=UTC)
EPOCH = "2026-12-15T00:00:00"
LEO, GEO = 15.5, 1.0027


def elements(**mean_motion_by_id: float) -> pa.Table:
    records = [
        omm_record(NORAD_CAT_ID=int(key[1:]), MEAN_MOTION=value, EPOCH=EPOCH)
        for key, value in mean_motion_by_id.items()
    ]
    table = parse_omm(records, source="spacetrack", snapshot_ts=TAKEN).table
    return validate_physics(table, TAKEN).valid


def inputs(orbits: pa.Table, *rows: dict[str, Any]) -> Inputs:
    return Inputs("c0", "20261215T080106Z", "20261215T081658Z", orbits, satcat(*rows))


@pytest.fixture
def tables() -> dict[str, pa.Table]:
    return compute(
        inputs(
            elements(n1=LEO, n2=LEO, n3=GEO, n4=LEO, n5=LEO, n100001=LEO, n9=LEO),
            obj(1, "STARLINK-1", owner="US", launch_date=date(2020, 5, 1)),
            obj(2, "STARLINK-2", owner="US", ops_status_code="-", launch_date=date(2021, 5, 1)),
            obj(3, "BIG GEO", owner="PRC", launch_date=date(2021, 6, 1)),
            obj(4, "OLD R/B", owner="CIS", object_type="R/B", launch_date=date(1970, 1, 1)),
            obj(5, "FENGYUN 1C DEB", owner="PRC", object_type="DEB", launch_date=date(1999, 5, 10)),
            obj(9, "GONE", owner="US", decay_date=date(2026, 12, 14), launch_date=date(2026, 1, 1)),
        )
    )


def test_summary_counts_objects_still_in_orbit(tables: dict[str, pa.Table]) -> None:
    [summary] = tables[SUMMARY].to_pylist()

    assert summary["day"] == date(2026, 12, 15)
    assert summary["objects"] == 6, "an object SATCAT reports as decayed is left out"
    assert (summary["payloads"], summary["active_payloads"]) == (3, 2)
    assert (summary["rocket_bodies"], summary["debris"], summary["unknown"]) == (1, 1, 1)
    assert (summary["six_digit_objects"], summary["leo_objects"]) == (1, 5)
    assert summary["satcat_in_orbit"] == 5
    assert summary["source_commit"] == "c0"


def test_population_is_split_by_regime_type_and_owner(tables: dict[str, pa.Table]) -> None:
    rows = {
        (r["regime"], r["object_type"], r["owner"]): (r["objects"], r["active_payloads"])
        for r in tables["population_daily"].to_pylist()
    }

    assert rows == {
        ("LEO", "PAY", "US"): (2, 1),
        ("GEO", "PAY", "PRC"): (1, 1),
        ("LEO", "R/B", "CIS"): (1, 0),
        ("LEO", "DEB", "PRC"): (1, 0),
        ("LEO", "UNK", "UNK"): (1, 0),
    }


def test_constellation_share_is_of_active_payloads(tables: dict[str, pa.Table]) -> None:
    rows = {r["constellation"]: r for r in tables["constellations"].to_pylist()}

    assert set(rows) == {"Starlink", "Other"}
    assert (rows["Starlink"]["payloads"], rows["Starlink"]["active_payloads"]) == (2, 1)
    assert rows["Starlink"]["share_of_active"] == pytest.approx(0.5)


def test_altitude_bands_hold_only_leo(tables: dict[str, pa.Table]) -> None:
    rows = tables["altitude_bands"].to_pylist()

    assert {r["band_km"] for r in rows} == {400}
    assert sum(r["objects"] for r in rows) == 5


def test_growth_follows_launches_and_decays_without_debris(tables: dict[str, pa.Table]) -> None:
    rows = {
        (r["year"], r["object_type"]): (r["in_orbit"], r["launched"], r["decayed"])
        for r in tables[GROWTH].to_pylist()
    }

    assert (1969, "R/B") not in rows
    assert rows[1970, "R/B"] == (1, 1, 0)
    assert rows[2020, "PAY"] == (1, 1, 0)
    assert rows[2021, "PAY"] == (3, 2, 0)
    assert rows[2026, "PAY"] == (3, 1, 1)
    assert not any(kind == "DEB" for _, kind in rows)


def test_growth_leaves_out_satellites_released_from_a_station() -> None:
    launch = date(1998, 11, 20)
    growth = compute(
        inputs(
            elements(n1=LEO),
            obj(1, "ISS (ZARYA)", intl_designator="1998-067A", launch_date=launch),
            obj(2, "FLOCK 1-1", intl_designator="1998-067DA", launch_date=launch),
            obj(3, "OTHER", intl_designator="1998-066B", launch_date=launch),
            obj(4, "NO DESIGNATOR", launch_date=launch),
            obj(5, "R/B", intl_designator="1998-067B", launch_date=launch, object_type="R/B"),
        )
    )[GROWTH].to_pylist()

    launched = {r["object_type"]: r["launched"] for r in growth if r["year"] == 1998}
    assert launched == {"PAY": 3, "R/B": 1}


def test_latest_element_set_of_objects_in_the_snapshot() -> None:
    records = [
        omm_record(NORAD_CAT_ID=1, EPOCH="2026-12-13T00:00:00"),
        omm_record(NORAD_CAT_ID=1, EPOCH="2026-12-14T00:00:00", MEAN_MOTION=15.6),
        omm_record(NORAD_CAT_ID=2, EPOCH="2026-12-14T00:00:00"),
    ]
    table = parse_omm(records, source="spacetrack", snapshot_ts=TAKEN).table

    [row] = latest_elements(table, {1}).to_pylist()

    assert (row["norad_id"], row["mean_motion"]) == (1, 15.6)
    assert latest_elements(table, set()).num_rows == 0


def test_totals_that_do_not_add_up_are_refused(tables: dict[str, pa.Table]) -> None:
    check(tables)

    with pytest.raises(AnalyticsError, match="population_daily adds up to 2, not 6"):
        check(tables | {"population_daily": tables["population_daily"].slice(0, 1)})


def test_thin_catalog_is_refused() -> None:
    tables = compute(inputs(elements(n1=LEO), *(obj(i, "X") for i in range(1, 11))))

    with pytest.raises(AnalyticsError, match="only 1 of 10 objects"):
        check(tables)


def test_paths() -> None:
    day = date(2026, 12, 15)

    assert table_path(SUMMARY, day) == "gold/catalog_summary/day=2026-12-15/data.parquet"
    assert table_path(GROWTH, day) == "gold/catalog_growth/data.parquet"
