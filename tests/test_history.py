"""GP history backfill (FR-CAT7): sample, plan, and downloads that never repeat."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pytest
from pydantic import SecretStr

from ingest.history import (
    BOUNDARIES,
    DEBRIS_CLOUDS,
    HistoryStore,
    SampleObject,
    download,
    plan,
    read_sample,
    select_sample,
    write_sample,
)
from ingest.satcat import SATCAT_SCHEMA
from ingest.sources import (
    Fetched,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from ingest.spacetrack import (
    GP_SUBJECT,
    HISTORY_SUBJECT,
    HistoryQuery,
    SpaceTrackClient,
    SpaceTrackSettings,
    block_after_account_refusal,
    unblock_history,
)
from tests.test_spacetrack import Clock, FakeSpaceTrack

NOW = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)


def obj(norad_id: int, name: str | None = "SAT", **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = dict.fromkeys(SATCAT_SCHEMA.names)
    row |= {
        "norad_id": norad_id,
        "object_name": name,
        "object_type": "PAY",
        "ops_status_code": "+",
        "launch_date": date(2020, 1, 1),
        "perigee_km": 500.0,
        "apogee_km": 520.0,
        "orbit_center": "EA",
        "snapshot_ts": NOW,
    }
    return row | overrides


def satcat(*rows: dict[str, Any]) -> pa.Table:
    return pa.Table.from_pylist(list(rows), schema=SATCAT_SCHEMA)


def full_satcat() -> pa.Table:
    rows = [obj(25544, "ISS (ZARYA)"), obj(48274, "CSS (TIANHE)")]
    rows += [obj(50_000 + i, f"STARLINK-{i}", perigee_km=300.0 + i) for i in range(300)]
    for n, cloud in enumerate(DEBRIS_CLOUDS):
        rows += [obj(30_000 + 100 * n + i, cloud, object_type="DEB") for i in range(60)]
    rows += [obj(10_000 + i, "SL-8 R/B", object_type="R/B") for i in range(70)]
    rows += [obj(11_000 + i, "OLD", decay_date=date(2025, 5, 1)) for i in range(70)]
    rows += [obj(12_000 + i, f"PAYLOAD {i}") for i in range(100)]
    return satcat(*rows)


class TestSample:
    def test_full_catalog_gives_500_objects_in_fixed_cohorts(self) -> None:
        sample = select_sample(full_satcat())

        assert len({o.norad_id for o in sample}) == len(sample) == 500
        assert Counter(o.cohort for o in sample) == {
            "station": 2,
            "starlink": 150,
            "debris-fengyun-1c": 40,
            "debris-cosmos-2251": 40,
            "debris-iridium-33": 40,
            "debris-cosmos-1408": 40,
            "rocket-body": 50,
            "reentered": 50,
            "payload": 88,
        }

    def test_selection_does_not_depend_on_row_order(self) -> None:
        table = full_satcat()
        backwards = table.take(list(range(table.num_rows))[::-1])

        assert select_sample(backwards) == select_sample(table)

    def test_cohort_is_spread_over_altitude(self) -> None:
        picked = [o.norad_id for o in select_sample(full_satcat()) if o.cohort == "starlink"]

        assert picked == [50_000 + i for i in range(0, 300, 2)]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"launch_date": BOUNDARIES[0]},  # launched inside the window
            {"launch_date": None},
            {"apogee_km": 35_786.0},  # transfer orbit: only the perigee is in LEO
            {"apogee_km": 2_000.0},
            {"apogee_km": None},
            {"perigee_km": None},
            {"orbit_center": "MO"},
            {"ops_status_code": "-"},
            {"decay_date": date(2024, 11, 30)},  # gone before the window
        ],
    )
    def test_unsuitable_objects_are_left_out(self, overrides: dict[str, Any]) -> None:
        assert select_sample(satcat(obj(1, **overrides))) == []

    def test_small_cohorts_are_not_filled_up(self) -> None:
        sample = select_sample(satcat(obj(1, "COSMOS 1408 DEB", object_type="DEB"), obj(2)))

        assert [(o.norad_id, o.cohort) for o in sample] == [
            (1, "debris-cosmos-1408"),
            (2, "payload"),
        ]

    def test_file_round_trip_and_frozen(self, tmp_path: Path) -> None:
        path = tmp_path / "sample.csv"
        sample = [SampleObject(25544, "station", "ISS (ZARYA)"), SampleObject(100123, "x", "A, B")]
        write_sample(sample, path)

        assert read_sample(path) == sample
        with pytest.raises(FileExistsError, match="frozen"):
            write_sample([], path)

    def test_duplicate_object_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "sample.csv"
        path.write_text("norad_id,cohort,object_name\n1,a,A\n1,b,A\n")

        with pytest.raises(ValueError, match="twice"):
            read_sample(path)


def objects(count: int) -> list[SampleObject]:
    return [SampleObject(i, "c", "") for i in range(1, count + 1)]


def requested(queries: list[HistoryQuery]) -> Counter[tuple[int, date]]:
    return Counter((i, q.start) for q in queries for i in q.norad_ids)


def rows_for(request: httpx.Request) -> list[dict[str, str]]:
    ids = request.url.path.split("/NORAD_CAT_ID/")[1].split("/")[0].split(",")
    return [{"NORAD_CAT_ID": i} for i in ids]


def answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=rows_for(request))


def setup(tmp_path: Path, fake: FakeSpaceTrack) -> tuple[SpaceTrackClient, StateStore, Clock]:
    clock = Clock(NOW)
    state = StateStore(tmp_path / "state.json")
    settings = SpaceTrackSettings(
        identity="me@example.com", password=SecretStr("pw"), base_url="https://st.test"
    )
    http = httpx.Client(base_url="https://st.test", transport=httpx.MockTransport(fake))
    client = SpaceTrackClient(settings, state, http=http, now=clock, sleep=clock.sleep)
    return client, state, clock


class TestPlan:
    def test_every_object_and_range_is_requested_exactly_once(self, tmp_path: Path) -> None:
        queries = plan(objects(500), HistoryStore(tmp_path))

        assert len(queries) == 40
        assert set(requested(queries).values()) == {1}
        assert len(requested(queries)) == 500 * 4

    def test_appended_objects_do_not_repeat_old_ones(self, tmp_path: Path) -> None:
        store = HistoryStore(tmp_path)
        client, _, _ = setup(tmp_path, FakeSpaceTrack(gp=answer))
        download(plan(objects(60), store), client, store)

        assert plan(objects(60), store) == []
        assert {i for i, _ in requested(plan(objects(75), store))} == set(range(61, 76))

    def test_query_path(self) -> None:
        query = HistoryQuery((25544, 100123), date(2024, 12, 1), date(2025, 6, 1))

        assert query.path == (
            "/basicspacedata/query/class/gp_history/NORAD_CAT_ID/25544,100123"
            "/EPOCH/2024-12-01--2025-06-01/orderby/NORAD_CAT_ID/format/json"
        )


class TestDownload:
    def test_one_session_one_query_per_minute(self, tmp_path: Path) -> None:
        fake, store = FakeSpaceTrack(gp=answer), HistoryStore(tmp_path / "history")
        client, _, clock = setup(tmp_path, fake)

        download(plan(objects(60), store), client, store)

        assert fake.paths.count("/ajaxauth/login") == fake.paths.count("/ajaxauth/logout") == 1
        assert len(fake.requests) == 8 + 2
        assert clock.slept == [60.0] * 7

    def test_responses_are_stored_as_received_with_provenance(self, tmp_path: Path) -> None:
        store = HistoryStore(tmp_path / "history")
        client, _, _ = setup(tmp_path, FakeSpaceTrack(gp=answer))

        download(plan(objects(2), store)[:1], client, store)

        [body] = [p for p in store.root.rglob("*.json") if not p.name.endswith(".meta.json")]
        assert body.relative_to(store.root) == Path("2024-12-01_2025-06-01/20261215T083000Z.json")
        assert json.loads(body.read_bytes()) == [{"NORAD_CAT_ID": "1"}, {"NORAD_CAT_ID": "2"}]
        [file] = store.files()
        assert (file.path, file.norad_ids, file.rows) == (body, (1, 2), 2)
        assert file.url == "https://st.test" + plan(objects(2), HistoryStore(tmp_path))[0].path

    def test_interrupted_run_continues_without_repeating(self, tmp_path: Path) -> None:
        sent: list[str] = []

        def third_times_out(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            if len(sent) == 3:
                raise httpx.ReadTimeout("timed out", request=request)
            return answer(request)

        fake, store = FakeSpaceTrack(gp=third_times_out), HistoryStore(tmp_path / "history")
        client, state, _ = setup(tmp_path, fake)

        with pytest.raises(TransientError):
            download(plan(objects(60), store), client, store)
        assert fake.paths[-1] == "/ajaxauth/logout"
        assert state.get(HISTORY_SUBJECT).blocked_reason is None
        assert len(store.files()) == 2

        download(plan(objects(60), store), client, store)
        assert plan(objects(60), store) == []
        answered = [p for n, p in enumerate(sent, start=1) if n != 3]
        assert len(answered) == len(set(answered)) == 8

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            (httpx.Response(200, content=b"[{"), "unreadable"),
            (httpx.Response(200, content=b"<html></html>"), "unreadable"),
            (httpx.Response(200, json=[{"NORAD_CAT_ID": "999"}]), "not asked for"),
            (httpx.Response(503), "503"),
            (httpx.Response(401), "session expired"),
        ],
    )
    def test_unusable_response_stops_and_is_not_marked_done(
        self, tmp_path: Path, response: httpx.Response, message: str
    ) -> None:
        store = HistoryStore(tmp_path / "history")
        client, state, _ = setup(tmp_path, FakeSpaceTrack(gp=lambda r: response))

        with pytest.raises(TransientError, match=message):
            download(plan(objects(2), store), client, store)

        assert store.files() == []
        assert state.get(HISTORY_SUBJECT).blocked_reason is None

    def test_refusal_blocks_until_a_human_unblocks(self, tmp_path: Path) -> None:
        fake, store = FakeSpaceTrack(gp=lambda r: httpx.Response(429)), HistoryStore(tmp_path / "h")
        client, state, _ = setup(tmp_path, fake)

        with pytest.raises(SourceRefusedError):
            download(plan(objects(2), store), client, store)
        requests = len(fake.requests)
        with pytest.raises(SourceBlockedError, match="unblock"):
            download(plan(objects(2), store), client, store)

        assert len(fake.requests) == requests
        assert unblock_history(state).blocked_reason is None


@pytest.mark.parametrize(
    ("status", "blocked"), [(200, True), (403, True), (429, True), (404, False)]
)
def test_live_catalog_stops_only_when_the_account_was_refused(
    tmp_path: Path, status: int, blocked: bool
) -> None:
    live = StateStore(tmp_path / "live.json")

    block_after_account_refusal(live, SourceRefusedError("Space-Track", "h", status, "/x"))

    assert (live.get(GP_SUBJECT).blocked_reason is not None) is blocked


def test_sidecar_marks_a_download_complete(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    query = HistoryQuery((1,), BOUNDARIES[0], BOUNDARIES[1])
    body = store.save(query, Fetched("h", "u", b"[]", NOW, None, None), 0)
    assert store.covered(query.start, query.end) == {1}

    body.with_suffix(".meta.json").unlink()

    assert store.covered(query.start, query.end) == set()
