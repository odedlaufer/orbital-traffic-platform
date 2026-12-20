"""Space-Track client politeness rules (ADR-0006), with a mocked HTTP layer and clock."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from ingest.sources import (
    Fetched,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)
from ingest.spacetrack import GP_QUERY, SpaceTrackClient, SpaceTrackSettings, unblock

T0 = datetime(2026, 11, 29, 10, 17, 0, tzinfo=UTC)
CATALOG = b'[{"NORAD_CAT_ID": "25544"}, {"NORAD_CAT_ID": "100123"}]'
Handler = Callable[[httpx.Request], httpx.Response]


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.current = start
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.current += timedelta(seconds=seconds)


class FakeSpaceTrack:
    def __init__(self, login: Handler | None = None, gp: Handler | None = None) -> None:
        self.login = login or (lambda r: httpx.Response(200, text=""))
        self.gp = gp or (lambda r: httpx.Response(200, content=CATALOG))
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/ajaxauth/login":
            return self.login(request)
        if request.url.path == "/ajaxauth/logout":
            return httpx.Response(200)
        return self.gp(request)

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def make(tmp_path: Path, fake: FakeSpaceTrack, clock: Clock) -> tuple[SpaceTrackClient, StateStore]:
    store = StateStore(tmp_path / "spacetrack.json")
    settings = SpaceTrackSettings(
        identity="me@example.com", password=SecretStr("pw"), base_url="https://st.test"
    )
    http = httpx.Client(
        base_url="https://st.test", transport=httpx.MockTransport(fake), follow_redirects=False
    )
    return SpaceTrackClient(settings, store, http=http, now=clock, sleep=clock.sleep), store


GP_PATH = (
    "/basicspacedata/query/class/gp"
    "/decay_date/null-val/epoch/>now-10/orderby/norad_cat_id/format/json"
)


def test_fetch_logs_in_queries_and_logs_out(tmp_path: Path) -> None:
    fake = FakeSpaceTrack()
    client, store = make(tmp_path, fake, Clock())

    outcome = client.fetch_gp()

    assert isinstance(outcome, Fetched)
    assert outcome.body == CATALOG
    assert outcome.group == "spacetrack-gp"
    assert fake.paths == ["/ajaxauth/login", GP_PATH, "/ajaxauth/logout"]
    form = parse_qs(fake.requests[0].content.decode())
    assert form == {"identity": ["me@example.com"], "password": ["pw"]}
    assert store.get("spacetrack-gp").last_success_at == T0
    assert len(store.requests_since(T0 - timedelta(minutes=1))) == 3


def test_gp_query_uses_the_documented_filter() -> None:
    assert "decay_date/null-val/epoch/%3Enow-10" in GP_QUERY
    assert GP_QUERY.endswith("/format/json")


def test_second_query_within_the_hour_makes_no_request(tmp_path: Path) -> None:
    clock = Clock()
    fake = FakeSpaceTrack()
    client, _ = make(tmp_path, fake, clock)
    client.fetch_gp()

    clock.current += timedelta(minutes=50)
    outcome = client.fetch_gp()

    assert isinstance(outcome, Skipped)
    assert outcome.next_allowed_at == T0 + timedelta(hours=1)
    assert len(fake.requests) == 3


@pytest.mark.parametrize(
    ("start", "resume"),
    [
        (
            datetime(2026, 11, 29, 11, 0, 30, tzinfo=UTC),
            datetime(2026, 11, 29, 11, 1, 5, tzinfo=UTC),
        ),
        (
            datetime(2026, 11, 29, 10, 59, 30, tzinfo=UTC),
            datetime(2026, 11, 29, 11, 1, 5, tzinfo=UTC),
        ),
    ],
)
def test_never_queries_at_minute_00_or_59(
    tmp_path: Path, start: datetime, resume: datetime
) -> None:
    clock = Clock(start)
    fake = FakeSpaceTrack()
    client, store = make(tmp_path, fake, clock)

    client.fetch_gp()

    assert clock.slept, "client must wait before querying"
    assert store.get("spacetrack-gp").last_attempt_at == resume


def test_failed_login_blocks_without_querying(tmp_path: Path) -> None:
    fake = FakeSpaceTrack(login=lambda r: httpx.Response(200, json={"Login": "Failed"}))
    client, store = make(tmp_path, fake, Clock())

    with pytest.raises(SourceRefusedError):
        client.fetch_gp()

    assert fake.paths == ["/ajaxauth/login"]
    assert store.get("spacetrack-gp").blocked_reason == "login failed (HTTP 200)"


@pytest.mark.parametrize("status", [500, 503])
def test_server_error_at_login_is_transient(tmp_path: Path, status: int) -> None:
    clock = Clock()
    logins = iter([httpx.Response(status), httpx.Response(200, text="")])
    fake = FakeSpaceTrack(login=lambda r: next(logins))
    client, store = make(tmp_path, fake, clock)

    with pytest.raises(TransientError, match=f"HTTP {status}"):
        client.fetch_gp()

    assert fake.paths == ["/ajaxauth/login"]
    assert store.get("spacetrack-gp").blocked_reason is None
    clock.current += timedelta(hours=2)
    assert isinstance(client.fetch_gp(), Fetched)


@pytest.mark.chaos("CH-1")
@pytest.mark.parametrize("status", [401, 403, 429])
def test_refusal_blocks_and_still_logs_out(tmp_path: Path, status: int) -> None:
    clock = Clock()
    fake = FakeSpaceTrack(gp=lambda r: httpx.Response(status))
    client, _ = make(tmp_path, fake, clock)

    with pytest.raises(SourceRefusedError) as exc:
        client.fetch_gp()
    assert exc.value.status == status
    assert fake.paths[-1] == "/ajaxauth/logout"

    clock.current += timedelta(days=1)
    with pytest.raises(SourceBlockedError, match="unblock"):
        client.fetch_gp()
    assert len(fake.requests) == 3


def test_error_object_inside_200_is_a_refusal(tmp_path: Path) -> None:
    fake = FakeSpaceTrack(
        gp=lambda r: httpx.Response(200, json={"error": "You've violated your query rate limit."})
    )
    client, store = make(tmp_path, fake, Clock())

    with pytest.raises(SourceRefusedError, match="rate limit"):
        client.fetch_gp()

    reason = store.get("spacetrack-gp").blocked_reason
    assert reason is not None
    assert "rate limit" in reason


def test_server_error_is_transient_and_counts_as_the_hourly_attempt(tmp_path: Path) -> None:
    clock = Clock()
    fake = FakeSpaceTrack(gp=lambda r: httpx.Response(503))
    client, store = make(tmp_path, fake, clock)

    with pytest.raises(TransientError):
        client.fetch_gp()

    assert store.get("spacetrack-gp").blocked_reason is None
    clock.current += timedelta(minutes=10)
    assert isinstance(client.fetch_gp(), Skipped)


def test_network_failure_is_transient(tmp_path: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    client, store = make(tmp_path, FakeSpaceTrack(login=broken), Clock())

    with pytest.raises(TransientError):
        client.fetch_gp()
    assert store.get("spacetrack-gp").last_attempt_at is None


def test_timed_out_query_counts_as_the_hourly_attempt(tmp_path: Path) -> None:
    def times_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    clock = Clock()
    fake = FakeSpaceTrack(gp=times_out)
    client, store = make(tmp_path, fake, clock)

    with pytest.raises(TransientError):
        client.fetch_gp()

    assert store.get("spacetrack-gp").last_attempt_at == T0
    clock.current += timedelta(minutes=10)
    assert isinstance(client.fetch_gp(), Skipped)
    assert fake.paths.count(GP_PATH) == 1


def test_full_minute_window_is_waited_out(tmp_path: Path) -> None:
    clock = Clock()
    fake = FakeSpaceTrack()
    client, store = make(tmp_path, fake, clock)
    for second in range(29):
        store.record_request(T0 - timedelta(seconds=59 - second))

    client.fetch_gp()

    assert clock.slept, "client must wait for the per-minute window"
    assert len(fake.requests) == 3


def test_exhausted_hourly_budget_stops_before_any_request(tmp_path: Path) -> None:
    fake = FakeSpaceTrack()
    client, store = make(tmp_path, fake, Clock())
    for minute in range(298):
        store.record_request(T0 - timedelta(minutes=59) + timedelta(seconds=minute * 10))

    with pytest.raises(TransientError, match="hourly"):
        client.fetch_gp()
    assert fake.requests == []


def test_unblock_keeps_the_hourly_limit(tmp_path: Path) -> None:
    fake = FakeSpaceTrack(gp=lambda r: httpx.Response(429))
    client, store = make(tmp_path, fake, Clock())
    with pytest.raises(SourceRefusedError):
        client.fetch_gp()

    unblock(store)

    assert isinstance(client.fetch_gp(), Skipped)
