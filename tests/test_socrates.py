"""Comparison with SOCRATES (VAL-1 to VAL-3), on a report made from a known screening."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pytest

from ingest.celestrak import SOCRATES_URL, CelesTrakClient
from ingest.omm import parse_omm
from ingest.sources import StateStore
from screening.engine import Settings
from screening.parallel import screen
from tests.test_history import obj, satcat
from tests.test_screening import START, crowded_shell, elements, passes
from validation.socrates import (
    ReportFormatError,
    choose_elements,
    compare,
    newest_report,
    parse_report,
    report_epochs,
)
from validation.step_size import difference, step_sizes, write_rows

HEADER = (
    "NORAD_CAT_ID_1,OBJECT_NAME_1,DSE_1,NORAD_CAT_ID_2,OBJECT_NAME_2,DSE_2,TCA,TCA_RANGE,"
    "TCA_RELATIVE_SPEED,MAX_PROB,DILUTION"
)
EPOCH = datetime(2026, 12, 15, 6, tzinfo=UTC)
WRITTEN = datetime(2026, 12, 15, 7, tzinfo=UTC)
HOURS = 4.0
OBJECTS = 150


def line(one: int, other: int, tca: datetime, range_km: float, epoch: datetime = EPOCH) -> str:
    """Like a line of sort-minRange.csv; the names are not used."""
    age = (tca - epoch) / timedelta(days=1)
    moment = f"{tca:%Y-%m-%d %H:%M:%S}.{tca.microsecond // 1000:03d}"
    return f"{one},A [+],{age:.3f},{other},B [-],{age:.3f},{moment},{range_km:.3f},9.960,0.1,0"


def report(*lines: str) -> bytes:
    return "\r\n".join([HEADER, *lines]).encode()


@pytest.fixture(scope="module")
def shell() -> list[dict[str, Any]]:
    return crowded_shell(OBJECTS)


@pytest.fixture(scope="module")
def truth(shell: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a correct report would hold for the first hours."""
    settings = Settings(START, hours=HOURS)
    rows: list[dict[str, Any]] = screen(
        elements(*shell), settings, workers=1
    ).conjunctions.to_pylist()
    assert len(rows) > 10
    return rows


def lines(rows: list[dict[str, Any]]) -> list[str]:
    """The active satellite comes first in a report, whatever its number."""
    return [line(r["secondary_id"], r["primary_id"], r["tca"], r["miss_km"]) for r in rows]


def lake(records: list[dict[str, Any]], *later: dict[str, Any]) -> pa.Table:
    """Element sets in the lake: those of the report, and newer ones for some objects."""
    parsed = parse_omm([*records, *later], source="spacetrack", snapshot_ts=START)
    assert not parsed.rejected
    return parsed.table


CATALOG = satcat(*(obj(n, f"SAT{chr(65 + n % 26)}-{n}") for n in range(1, OBJECTS + 1)))


def run(body: bytes, table: pa.Table, metadata: pa.Table = CATALOG) -> Any:
    return compare(parse_report(body), WRITTEN, table, metadata, hours=HOURS, workers=1)


def test_report_is_read_in_time_order() -> None:
    late, early = START + timedelta(hours=2, milliseconds=751), START + timedelta(seconds=4)

    table = parse_report(report(line(66397, 100_450, late, 0.004), line(5, 2, early, 1.25)))

    assert table.column("tca").to_pylist() == [early, late]
    assert table.column("event").to_pylist() == [0, 1]
    assert table.column("norad_id_2").to_pylist() == [2, 100_450]
    assert table.column("range_km").to_pylist() == [1.25, 0.004]
    epochs = report_epochs(table)
    assert epochs[100_450] == pytest.approx(EPOCH.timestamp(), abs=45)


@pytest.mark.parametrize("body", [b"<html>blocked</html>", HEADER.encode(), b"A,B\r\n1,2"])
def test_other_layout_is_refused(body: bytes) -> None:
    with pytest.raises(ReportFormatError):
        parse_report(body)


def test_everything_is_found_with_the_same_elements(
    shell: list[dict[str, Any]], truth: list[dict[str, Any]]
) -> None:
    newer = {"EPOCH": "2026-12-15T06:40:00.000000", "MEAN_ANOMALY": 200.0}

    result = run(report(*lines(truth)), lake(shell, *(r | newer for r in shell[:40])))

    summary = result.summary
    assert summary["events"] == summary["same_elements"] == len(truth)
    assert summary["recall_same_elements"] == 1.0
    assert summary["recall_other_elements"] is None
    assert summary["extra_unexplained"] == 0
    assert summary["median_tca_difference_s"] < 0.001
    assert summary["p95_miss_difference_km"] < 0.001
    assert str(result.events.schema.field("our_tca").type) == "timestamp[us, tz=UTC]"


def test_longer_steps_find_the_same_events(
    shell: list[dict[str, Any]], truth: list[dict[str, Any]], tmp_path: Path
) -> None:
    body = parse_report(report(*lines(truth)))

    results = list(step_sizes(body, WRITTEN, lake(shell), CATALOG, hours=HOURS, workers=1))

    rows = [result.numbers for result in results]
    assert [row["step_s"] for row in rows] == [30.0, 60.0, 120.0]
    assert {row["same_elements_found"] for row in rows} == {len(truth)}
    assert len({row["approaches"] for row in rows}) == 1
    assert not any(result.lost or result.gained for result in results)
    write_rows(rows, tmp_path / "steps.csv")
    assert len((tmp_path / "steps.csv").read_text().splitlines()) == 4


def test_differences_between_two_step_sizes() -> None:
    reference = passes(
        (1, 2, 0.0, 1.0, 10.0),  # half a second later in the other
        (1, 2, 1.0, 2.0, 10.0),  # only here
        (3, 4, 2.0, 4.9999, 10.0),  # beyond 5 km in the other
        (5, 6, 3.0, 5.2, 10.0),  # reported in neither
    )
    other = passes((1, 2, 0.5 / 3600, 1.0, 10.0), (3, 4, 2.0, 5.0001, 10.0))

    assert [(row[0], row[3], row[5]) for row in difference(reference, other)] == [
        (1, 2.0, None),
        (3, 4.9999, 5.0001),
    ]
    assert difference(other, reference) == []


def test_event_without_the_elements_of_the_report_is_counted_apart(
    shell: list[dict[str, Any]], truth: list[dict[str, Any]]
) -> None:
    moved = truth[0]["primary_id"]
    records = [
        r | {"EPOCH": "2026-12-15T04:00:00.000000", "MEAN_ANOMALY": r["MEAN_ANOMALY"] / 2}
        if r["NORAD_CAT_ID"] == moved
        else r
        for r in shell
    ]

    summary = run(report(*lines(truth)), lake(records)).summary

    touched = sum(moved in (r["primary_id"], r["secondary_id"]) for r in truth)
    assert summary["other_elements"] == touched
    assert summary["other_elements_found"] < touched
    assert summary["recall_same_elements"] == 1.0


def test_reasons_for_events_that_we_do_not_have(
    shell: list[dict[str, Any]], truth: list[dict[str, Any]]
) -> None:
    high = shell[0] | {"NORAD_CAT_ID": 900, "MEAN_MOTION": 1.0}
    gone = shell[0] | {"NORAD_CAT_ID": 901}
    catalog = pa.concat_tables([CATALOG, satcat(obj(901, "GONE", decay_date=date(2026, 12, 15)))])
    when = START + timedelta(hours=1)
    body = report(
        *lines(truth),
        line(1, 900, when, 2.0),  # an object far above low Earth orbit
        line(1, 901, when, 2.0),  # an object that has come down
        line(1, 800, when, 2.0),  # an object that we do not know
        line(1, 2, when, 2.0),  # never happened
        line(1, 2, START + timedelta(hours=HOURS + 1), 2.0),  # after the window
    )

    result = run(body, lake([*shell, high, gone]), catalog)

    outcomes = result.events.column("outcome").to_pylist()
    assert result.summary["events"] == len(truth) + 4
    assert outcomes.count("object not screened") == 2
    assert outcomes.count("object not in our catalog") == 1
    assert outcomes.count("missed") == 1
    assert result.summary["same_elements_found"] == len(truth)
    assert result.summary["recall_same_elements"] == pytest.approx(len(truth) / (len(truth) + 1))


def test_window_without_events(shell: list[dict[str, Any]]) -> None:
    body = parse_report(report(line(1, 2, START + timedelta(minutes=45), 2.0)))

    summary = compare(body, WRITTEN, lake(shell), CATALOG, hours=0.5, workers=1).summary

    assert (summary["events"], summary["recall_same_elements"]) == (0, None)


def test_our_extra_events_have_a_reason(
    shell: list[dict[str, Any]], truth: list[dict[str, Any]]
) -> None:
    ids = [{r["primary_id"], r["secondary_id"]} for r in truth]
    # An event whose objects also have others, so that the report still names both.
    hidden = next(
        n
        for n, pair in enumerate(ids)
        if truth[n]["miss_km"] < 4.8
        and all(any(i in other for m, other in enumerate(ids) if m != n) for i in pair)
    )
    body = report(*lines([r for n, r in enumerate(truth) if n != hidden]))

    assert run(body, lake(shell)).extra.column("reason").to_pylist() == ["unexplained"]

    # SOCRATES leaves out debris with debris, and active satellites of one fleet.
    debris = satcat(*(obj(n, "DEB", object_type="DEB") for n in range(1, OBJECTS + 1)))
    fleet = satcat(*(obj(n, f"STARLINK-{n}") for n in range(1, OBJECTS + 1)))
    assert run(body, lake(shell), debris).extra.num_rows == 0
    assert run(body, lake(shell), fleet).extra.num_rows == 0


def test_elements_from_after_the_report_are_not_used() -> None:
    record = crowded_shell(1)[0]
    times = ["2026-12-15T02:00:00", "2026-12-15T06:00:30", "2026-12-15T09:00:00"]
    table = lake([record | {"EPOCH": f"{time}.000000"} for time in times])

    def chosen(epochs: dict[int, float]) -> tuple[int, bool]:
        rows, about = choose_elements(table, epochs, WRITTEN)
        return rows.column("epoch")[0].as_py().hour, about.column("same_elements")[0].as_py()

    assert chosen({1: EPOCH.timestamp()}) == (6, True)
    assert chosen({1: EPOCH.timestamp() - 3 * 3600}) == (6, False)
    assert chosen({}) == (6, False)
    late = lake([record | {"EPOCH": "2026-12-15T09:00:00.000000"}])
    assert choose_elements(late, {}, WRITTEN)[0].num_rows == 0


def test_report_is_downloaded_once(tmp_path: Path) -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        headers = {"Last-Modified": "Tue, 15 Dec 2026 06:34:39 GMT"}
        return httpx.Response(200, content=b"report", headers=headers)

    http = httpx.Client(transport=httpx.MockTransport(answer))
    client = CelesTrakClient(StateStore(tmp_path / "state.json"), http=http, now=lambda: START)

    first = newest_report(client, tmp_path / "socrates")
    again = newest_report(client, tmp_path / "socrates")

    assert first == again == (b"report", datetime(2026, 12, 15, 6, 34, 39, tzinfo=UTC))
    assert requests == [SOCRATES_URL]
