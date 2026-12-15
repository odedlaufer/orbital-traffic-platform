"""SATCAT CSV parsing (FR-CAT5) on hand-written rows in CelesTrak's CSV layout."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pyarrow as pa
import pytest

from ingest.satcat import SATCAT_SCHEMA, is_active, parse_satcat_csv

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
HEADER = (
    "OBJECT_NAME,OBJECT_ID,NORAD_CAT_ID,OBJECT_TYPE,OPS_STATUS_CODE,OWNER,LAUNCH_DATE,"
    "LAUNCH_SITE,DECAY_DATE,PERIOD,INCLINATION,APOGEE,PERIGEE,RCS,DATA_STATUS_CODE,"
    "ORBIT_CENTER,ORBIT_TYPE"
)
ISS = "ISS (ZARYA),1998-067A,25544,PAY,+,ISS,1998-11-20,TYMSC,,92.90,51.64,419,413,399.0524,,EA,ORB"
SIX_DIGIT = (
    "STARLINK-99999,2026-201A,100123,PAY,+,US,2026-10-01,AFETR,,95.60,53.05,550,548,,,EA,ORB"
)
DECAYED = (
    '"SL-1 R/B",1957-001A,1,R/B,D,CIS,1957-10-04,TYMSC,1957-12-01,'
    "96.19,65.10,938,214,20.4200,,EA,IMP"
)
DEBRIS = (
    "FENGYUN 1C DEB,1999-025XA,31141,DEB,,PRC,1999-05-10,TSC,,101.40,98.80,850,800,0.0100,,EA,ORB"
)


def csv(*rows: str) -> bytes:
    return ("\n".join([HEADER, *rows]) + "\n").encode()


def parse(*rows: str) -> pa.Table:
    result = parse_satcat_csv(csv(*rows), snapshot_ts=NOW)
    assert result.rejected == []
    return result.table


def test_rows_are_typed() -> None:
    table = parse(ISS, SIX_DIGIT, DECAYED, DEBRIS)

    assert table.schema == SATCAT_SCHEMA
    iss, six, decayed, debris = table.to_pylist()
    assert iss["norad_id"] == 25544
    assert iss["launch_date"] == date(1998, 11, 20)
    assert iss["decay_date"] is None
    assert iss["rcs_m2"] == pytest.approx(399.0524)
    assert iss["perigee_km"] == 413
    assert six["norad_id"] == 100123
    assert six["rcs_m2"] is None
    assert decayed["object_name"] == "SL-1 R/B"
    assert decayed["object_type"] == "R/B"
    assert decayed["decay_date"] == date(1957, 12, 1)
    assert debris["ops_status_code"] is None
    assert debris["snapshot_ts"] == NOW


def test_byte_order_mark_is_ignored() -> None:
    result = parse_satcat_csv(b"\xef\xbb\xbf" + csv(ISS), snapshot_ts=NOW)

    assert result.table.column("norad_id").to_pylist() == [25544]


def test_bad_rows_are_rejected_with_reasons() -> None:
    unknown_type = ISS.replace(",PAY,", ",XYZ,").replace("25544", "2")
    bad_number = ISS.replace("25544", "abc")
    bad_date = ISS.replace("1998-11-20", "1998-13-40").replace("25544", "3")

    result = parse_satcat_csv(csv(ISS, unknown_type, bad_number, bad_date), snapshot_ts=NOW)

    assert result.table.column("norad_id").to_pylist() == [25544]
    assert [(r.index, r.norad_id) for r in result.rejected] == [(1, "2"), (2, "abc"), (3, "3")]
    assert "unknown object type" in result.rejected[0].reason
    assert "NORAD_CAT_ID" in result.rejected[1].reason
    assert "LAUNCH_DATE" in result.rejected[2].reason


def test_wrong_file_is_refused() -> None:
    with pytest.raises(ValueError, match="not a SATCAT CSV"):
        parse_satcat_csv(b'[{"NORAD_CAT_ID": 1}]', snapshot_ts=NOW)


def test_malformed_csv_is_refused() -> None:
    oversized_field = b'"' + b"x" * 200_000 + b'"'

    with pytest.raises(ValueError, match="not a SATCAT CSV"):
        parse_satcat_csv(oversized_field, snapshot_ts=NOW)


def test_naive_snapshot_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_satcat_csv(csv(ISS), snapshot_ts=datetime(2026, 11, 29))  # noqa: DTZ001


@pytest.mark.parametrize(
    ("code", "active"),
    [
        ("+", True),
        ("P", True),
        ("B", True),
        ("S", True),
        ("X", True),
        ("-", False),
        ("D", False),
        ("?", False),
        (None, False),
    ],
)
def test_active_status_codes(code: str | None, active: bool) -> None:
    assert is_active(code) is active
