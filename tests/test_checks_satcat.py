"""SATCAT checks (DQ-01, DQ-02, DQ-09) on hand-written rows in CelesTrak's CSV layout."""

from __future__ import annotations

import pyarrow as pa

from tests.test_satcat import DEBRIS, DECAYED, ISS, SIX_DIGIT, csv, parse
from validate.checks import check_satcat_expectations, check_satcat_payload


def outcomes(current: bytes, previous: bytes | None) -> dict[str, bool]:
    return {r.check: r.passed for r in check_satcat_payload(current, previous)}


def test_first_catalog_passes() -> None:
    assert outcomes(csv(ISS, SIX_DIGIT), None) == {"DQ-01": True, "DQ-09": True}


def test_growing_catalog_passes() -> None:
    assert outcomes(csv(ISS, SIX_DIGIT, DEBRIS), csv(ISS, SIX_DIGIT)) == {
        "DQ-01": True,
        "DQ-09": True,
    }


def test_shrinking_catalog_is_blocked() -> None:
    assert outcomes(csv(ISS, SIX_DIGIT), csv(ISS, SIX_DIGIT, DEBRIS))["DQ-01"] is False


def test_lost_six_digit_objects_are_blocked() -> None:
    assert outcomes(csv(ISS, DEBRIS, DECAYED), csv(ISS, SIX_DIGIT)) == {
        "DQ-01": True,
        "DQ-09": False,
    }


def test_unreadable_csv_is_blocked() -> None:
    [result] = check_satcat_payload(b"name,value\nx,1\n", None)
    assert (result.check, result.passed) == ("DQ-01", False)


def test_clean_catalog_meets_expectations() -> None:
    result = check_satcat_expectations(parse(ISS, SIX_DIGIT, DECAYED, DEBRIS))
    assert result.passed, result.detail
    assert result.subject == "satcat"


def test_duplicate_catalog_number_fails_expectations() -> None:
    table = pa.concat_tables([parse(ISS), parse(ISS, DEBRIS)])
    result = check_satcat_expectations(table)
    assert not result.passed
    assert "expect_column_values_to_be_unique(norad_id)" in result.observed["failed"]
