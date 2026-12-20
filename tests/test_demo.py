"""The SLO report of `make demo`: values from the newest catalog, gold rows and the report text."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from demo.slos import (
    GLOBE,
    Catalog,
    Slo,
    api_slo,
    catalog_slos,
    guarded,
    report_lines,
    screening_slo,
    socrates_slos,
    source_updated,
)


def catalog(rejected: int = 0, minutes: float = 12.5) -> Catalog:
    updated = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    results = [
        {"check": "DQ-01", "subject": "satcat", "observed": {"records": 1}},
        {"check": "DQ-01", "subject": "spacetrack-gp", "observed": {"records": 32_736}},
        {"check": "DQ-09", "subject": "spacetrack-gp", "observed": {"six_digit": 1_689}},
        {
            "check": "DQ-03/05",
            "subject": "silver",
            "observed": {"rows_checked": 40_000, "rejected": rejected},
        },
    ]
    return Catalog(
        "ingest-spacetrack-20261220T100000Z",
        updated,
        updated + timedelta(minutes=minutes),
        {"results": results},
    )


def by_name(slos: list[Slo]) -> dict[str, Slo]:
    return {s.name: s for s in slos}


def test_a_clean_catalog_meets_its_four_slos() -> None:
    slos = by_name(catalog_slos(catalog()))
    assert slos["Catalog freshness"].value == "12.5 min"
    assert slos["Catalog completeness"].value == "100.00% of 32,736 records"
    assert slos["6-digit coverage"].value == "1,689 objects, none quarantined"
    assert slos["Physics check pass rate"].value == "100.000% of 40,000 rows"
    assert all(s.met for s in slos.values())


def test_quarantined_rows_and_a_slow_merge_miss() -> None:
    slos = by_name(catalog_slos(catalog(rejected=100, minutes=45)))
    assert slos["Catalog freshness"].met is False
    assert slos["Catalog completeness"].met is False
    assert slos["Physics check pass rate"].value == "99.750% of 40,000 rows"
    assert slos["Physics check pass rate"].met is False


def test_nothing_yet_is_not_measured_rather_than_missed() -> None:
    slos = [*catalog_slos(None), screening_slo(None), *socrates_slos(None)]
    assert [s.met for s in slos] == [None] * 7


def test_screening_and_socrates_rows() -> None:
    run = screening_slo({"seconds": 754.0, "gp_snapshot": "20261220T101300Z"})
    assert (run.value, run.met) == ("12.6 min", True)
    assert "20261220T101300Z" in run.how
    summary = {
        "report": "20261220T120000Z",
        "recall_same_elements": 0.95,
        "same_elements_found": 190,
        "same_elements": 200,
        "median_miss_difference_km": 0.0123,
    }
    recall, miss = socrates_slos(summary)
    assert (recall.value, recall.met) == ("95.00% (190 of 200)", True)
    assert miss.value == "median difference 12.3 m"


def test_a_source_that_fails_is_reported_with_its_reason() -> None:
    def broken() -> list[Slo]:
        raise ConnectionError("lakeFS down")

    [slo] = guarded([("Screening runtime", "< 30 min")], broken)
    assert slo.met is None
    assert slo.value == "not measured: ConnectionError: lakeFS down"


def test_report_counts_measured_slos_only() -> None:
    lines = report_lines([screening_slo({"seconds": 60.0}), *socrates_slos(None), GLOBE])
    assert lines[0].startswith("ok     Screening runtime")
    assert lines[-1] == "1 of 1 measured SLOs met; 3 not measured here"


def test_a_source_that_stops_with_system_exit_is_reported_too() -> None:
    def stops() -> list[Slo]:
        raise SystemExit("the API has no approaches to sample objects from")

    [slo] = guarded([("API latency p95", "< 300 ms")], stops)
    assert slo.value == "not measured: SystemExit: the API has no approaches to sample objects from"


def test_the_source_update_is_the_newest_creation_date() -> None:
    records: list[dict[str, Any]] = [
        {"NORAD_CAT_ID": 1, "CREATION_DATE": "2026-12-20T09:41:23"},
        {"NORAD_CAT_ID": 2, "CREATION_DATE": "2026-12-20T09:58:02"},
        {"NORAD_CAT_ID": 3},
    ]
    assert source_updated(records) == datetime(2026, 12, 20, 9, 58, 2, tzinfo=UTC)
    assert source_updated([{"NORAD_CAT_ID": 1}]) is None


def test_a_payload_without_creation_dates_leaves_freshness_unmeasured() -> None:
    [fresh, *_] = catalog_slos(replace(catalog(), source_updated=None))
    assert (fresh.value, fresh.met) == ("no CREATION_DATE in the payload", None)


def api(serving: bool) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"serving": serving, "problem": "no catalog yet"})
        if request.url.path == "/conjunctions":
            return httpx.Response(
                200, json={"approaches": [{"primary_id": 25544, "secondary_id": 100123}]}
            )
        return httpx.Response(200, json={})

    return httpx.Client(base_url="http://api", transport=httpx.MockTransport(answer))


def test_api_latency_is_the_slowest_endpoint_p95() -> None:
    with api(serving=True) as client:
        slo = api_slo(client, count=5)
    assert slo.met is True
    assert slo.value.endswith(" ms")
    assert slo.how.startswith("slowest endpoint (")


def test_an_api_that_serves_nothing_is_not_measured() -> None:
    with api(serving=False) as client:
        slo = api_slo(client)
    assert (slo.value, slo.met) == ("API not serving: no catalog yet", None)
