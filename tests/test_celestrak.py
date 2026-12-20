"""CelesTrak client politeness rules (FR-CAT1, FR-OR2), with a mocked HTTP layer."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ingest.celestrak import (
    SATCAT_URL,
    USER_AGENT,
    CelesTrakClient,
    Fetched,
    NotModified,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
    unblock,
)

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
BODY = b'[{"NORAD_CAT_ID": 100123}]'


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current += delta


class FakeCelesTrak:
    """Records requests and answers with a scripted handler."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        content=BODY,
        headers={"ETag": '"v1"', "Last-Modified": "Sun, 29 Nov 2026 11:58:00 GMT"},
    )


def script(
    *handlers: Callable[[httpx.Request], httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """Answer successive requests with successive handlers."""
    remaining = list(handlers)

    def handle(request: httpx.Request) -> httpx.Response:
        return remaining.pop(0)(request)

    return handle


def not_modified(request: httpx.Request) -> httpx.Response:
    return httpx.Response(304)


def forbidden(request: httpx.Request) -> httpx.Response:
    return httpx.Response(403)


def make_client(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response], clock: Clock
) -> tuple[CelesTrakClient, FakeCelesTrak, StateStore]:
    fake = FakeCelesTrak(handler)
    store = StateStore(tmp_path / "state.json")
    http = httpx.Client(transport=httpx.MockTransport(fake), follow_redirects=False)
    return CelesTrakClient(store, http=http, now=clock), fake, store


def test_first_fetch_downloads_and_records_validators(tmp_path: Path) -> None:
    client, fake, store = make_client(tmp_path, ok, Clock())

    outcome = client.fetch_group("stations")

    assert isinstance(outcome, Fetched)
    assert outcome.body == BODY
    request = fake.requests[0]
    assert request.url.host == "celestrak.org"
    assert request.url.params["GROUP"] == "stations"
    assert request.url.params["FORMAT"] == "json"
    assert request.headers["User-Agent"] == USER_AGENT
    state = store.get("stations")
    assert (state.etag, state.last_status, state.last_success_at) == ('"v1"', 200, T0)


def test_second_call_in_same_cycle_makes_no_request(tmp_path: Path) -> None:
    clock = Clock()
    client, fake, _ = make_client(tmp_path, ok, clock)
    client.fetch_group("stations")

    clock.advance(timedelta(minutes=90))
    outcome = client.fetch_group("stations")

    assert isinstance(outcome, Skipped)
    assert len(fake.requests) == 1
    assert outcome.next_allowed_at == T0 + timedelta(hours=2) - timedelta(minutes=2)


def test_groups_are_limited_independently(tmp_path: Path) -> None:
    client, fake, _ = make_client(tmp_path, ok, Clock())

    client.fetch_group("stations")
    client.fetch_group("active")

    assert [r.url.params["GROUP"] for r in fake.requests] == ["stations", "active"]


def test_next_cycle_sends_conditional_request_and_handles_304(tmp_path: Path) -> None:
    clock = Clock()
    client, fake, store = make_client(tmp_path, script(ok, not_modified), clock)
    client.fetch_group("stations")

    clock.advance(timedelta(hours=2))
    outcome = client.fetch_group("stations")

    assert isinstance(outcome, NotModified)
    conditional = fake.requests[1]
    assert conditional.headers["If-None-Match"] == '"v1"'
    assert conditional.headers["If-Modified-Since"] == "Sun, 29 Nov 2026 11:58:00 GMT"
    state = store.get("stations")
    assert state.last_attempt_at == T0 + timedelta(hours=2)
    assert state.last_success_at == T0
    assert state.etag == '"v1"'


@pytest.mark.chaos("CH-1")
@pytest.mark.parametrize("status", [301, 403, 404, 429, 500, 503])
def test_any_refusal_blocks_the_group_without_retry(tmp_path: Path, status: int) -> None:
    clock = Clock()
    client, fake, store = make_client(tmp_path, lambda r: httpx.Response(status), clock)

    with pytest.raises(SourceRefusedError) as exc:
        client.fetch_group("stations")
    assert exc.value.status == status

    clock.advance(timedelta(days=1))
    with pytest.raises(SourceBlockedError, match="unblock stations"):
        client.fetch_group("stations")

    assert len(fake.requests) == 1
    assert store.get("stations").blocked_reason == f"HTTP {status} at 2026-11-29T12:00:00Z"


def test_redirects_are_refusals_not_followed(tmp_path: Path) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": "https://elsewhere.example/"})

    client, fake, _ = make_client(tmp_path, redirect, Clock())

    with pytest.raises(SourceRefusedError):
        client.fetch_group("stations")
    assert len(fake.requests) == 1


def test_unblock_clears_block_but_keeps_cycle_limit(tmp_path: Path) -> None:
    clock = Clock()
    client, fake, store = make_client(tmp_path, script(forbidden, ok), clock)
    with pytest.raises(SourceRefusedError):
        client.fetch_group("stations")

    unblock(store, "stations")
    assert isinstance(client.fetch_group("stations"), Skipped)

    clock.advance(timedelta(hours=2))
    assert isinstance(client.fetch_group("stations"), Fetched)
    assert len(fake.requests) == 2


def test_network_failure_is_transient_and_not_recorded(tmp_path: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    client, _, store = make_client(tmp_path, broken, Clock())

    with pytest.raises(TransientError):
        client.fetch_group("stations")
    assert store.get("stations").last_attempt_at is None


def test_state_survives_a_new_client(tmp_path: Path) -> None:
    clock = Clock()
    client, _, _ = make_client(tmp_path, ok, clock)
    client.fetch_group("stations")

    restarted, fake, _ = make_client(tmp_path, ok, clock)

    assert isinstance(restarted.fetch_group("stations"), Skipped)
    assert fake.requests == []


def test_satcat_is_fetched_at_most_once_per_day(tmp_path: Path) -> None:
    clock = Clock()
    client, fake, store = make_client(tmp_path, ok, clock)

    assert isinstance(client.fetch_satcat(), Fetched)
    assert str(fake.requests[0].url) == SATCAT_URL

    clock.advance(timedelta(hours=12))
    assert isinstance(client.fetch_satcat(), Skipped)
    clock.advance(timedelta(hours=12))
    assert isinstance(client.fetch_satcat(), Fetched)
    assert len(fake.requests) == 2
    assert store.get("satcat").last_success_at == T0 + timedelta(hours=24)


def test_satcat_and_groups_are_limited_independently(tmp_path: Path) -> None:
    client, fake, _ = make_client(tmp_path, ok, Clock())

    client.fetch_satcat()
    client.fetch_group("stations")

    assert len(fake.requests) == 2
