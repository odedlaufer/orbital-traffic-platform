"""Polite Space-Track client: full GP catalog (ADR-0006) and GP history (ADR-0007).

Rules enforced here, not left to the caller:

- Global request budget: fewer than 30 requests per minute and 300 per hour across login, query
  and logout. A full minute window is waited out; an exhausted hourly budget stops the run.
- `gp` at most once per hour, and never sent at minute :00 or :59 (the client waits until :01).
- Any refusal (401/403/429, other 4xx, a failed login, or an error object in a 200 response)
  blocks the source until a human runs `unblock`; nothing retries it.
- Server errors (5xx, at login too) and network failures raise `TransientError`. The `gp` attempt
  is recorded before the query is sent, so a query that fails or times out still counts as this
  hour's attempt and a retry waits for the next window.
- `gp_history`: one query per minute in one session, no retries. It keeps its own state file, so a
  backfill never writes the live catalog's state while a scheduled run is using it. At one query
  per minute both together stay far below the account limits.

Credentials come from `.env` (`SPACETRACK_IDENTITY`, `SPACETRACK_PASSWORD`, ENG-3). Raw records
stay in the local lake (ADR-0005).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from ingest.celestrak import USER_AGENT
from ingest.sources import (
    Fetched,
    FetchOutcome,
    GroupState,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    StateStore,
    TransientError,
)

SOURCE = "Space-Track"
GP_SUBJECT = "spacetrack-gp"
GP_QUERY = (
    "/basicspacedata/query/class/gp"
    "/decay_date/null-val/epoch/%3Enow-10/orderby/norad_cat_id/format/json"
)
GP_INTERVAL = timedelta(hours=1)
HISTORY_SUBJECT = "spacetrack-gp-history"
HISTORY_SPACING_S = 60.0
HISTORY_STATE_PATH = Path("data/state/spacetrack-history.json")
PER_MINUTE = 29
PER_HOUR = 299
LAST_MINUTE = 59
FORBIDDEN_MINUTES = (0, LAST_MINUTE)
DEFAULT_STATE_PATH = Path("data/state/spacetrack.json")
HTTP_OK = 200
ACCOUNT_REFUSALS = (HTTP_OK, 401, 403, 429)  # 200: an error object or a failed login
HTTP_UNAUTHORIZED = 401
HTTP_SERVER_ERROR = 500


class SpaceTrackSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SPACETRACK_", env_file=".env", extra="ignore", frozen=True
    )

    identity: str
    password: SecretStr
    base_url: str = "https://www.space-track.org"


@dataclass(frozen=True)
class HistoryQuery:
    """Element sets of some objects with an epoch between two dates."""

    norad_ids: tuple[int, ...]
    start: date
    end: date

    @property
    def path(self) -> str:
        ids = ",".join(str(i) for i in self.norad_ids)
        return (
            f"/basicspacedata/query/class/gp_history/NORAD_CAT_ID/{ids}"
            f"/EPOCH/{self.start}--{self.end}/orderby/NORAD_CAT_ID/format/json"
        )


class SpaceTrackClient:
    def __init__(
        self,
        settings: SpaceTrackSettings,
        store: StateStore,
        *,
        http: httpx.Client | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.store = store
        self.http = http or httpx.Client(
            base_url=settings.base_url,
            timeout=httpx.Timeout(300.0, connect=30.0),
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        )
        self.now = now
        self.sleep = sleep

    def fetch_gp(self) -> FetchOutcome:
        """Download the latest element set of every object in orbit (one `gp` query)."""
        state = self.store.get(GP_SUBJECT)
        if state.blocked_reason:
            raise SourceBlockedError(
                f"Space-Track is blocked ({state.blocked_reason}); review, then run "
                f"`python -m ingest.spacetrack unblock`"
            )
        if state.last_attempt_at and self.now() - state.last_attempt_at < GP_INTERVAL:
            return Skipped(
                GP_SUBJECT, "gp already queried this hour", state.last_attempt_at + GP_INTERVAL
            )
        if len(self.store.requests_since(self.now() - timedelta(hours=1))) + 3 > PER_HOUR:
            raise TransientError("hourly Space-Track request budget exhausted; try next cycle")

        self._avoid_forbidden_minutes()
        self._login()
        try:
            return self._query_gp(state)
        finally:
            self._logout()

    def fetch_history(
        self, queries: Sequence[HistoryQuery]
    ) -> Generator[tuple[HistoryQuery, Fetched]]:
        """Send `gp_history` queries one per minute, yielding each response before the next.

        The caller must store each response before asking for the next one.
        """
        state = self.store.get(HISTORY_SUBJECT)
        if state.blocked_reason:
            raise SourceBlockedError(
                f"the history backfill is blocked ({state.blocked_reason}); review, then run "
                f"`python -m ingest.history unblock`"
            )
        self._login(HISTORY_SUBJECT)
        try:
            for index, query in enumerate(queries):
                if index:
                    self.sleep(HISTORY_SPACING_S)
                yield query, self._query_history(query)
        finally:
            self._logout()

    # ------------------------------------------------------------------ requests

    def _login(self, subject: str = GP_SUBJECT) -> None:
        response = self._send(
            "POST",
            "/ajaxauth/login",
            data={
                "identity": self.settings.identity,
                "password": self.settings.password.get_secret_value(),
            },
        )
        if response.status_code >= HTTP_SERVER_ERROR:
            raise TransientError(f"Space-Track login: server error HTTP {response.status_code}")
        failed = response.status_code != HTTP_OK or "failed" in response.text.lower()
        if failed:
            self._block(subject, f"login failed (HTTP {response.status_code})")
            raise SourceRefusedError(SOURCE, subject, response.status_code, "/ajaxauth/login")

    def _logout(self) -> None:
        with contextlib.suppress(TransientError):  # the session expires anyway
            self._send("GET", "/ajaxauth/logout")

    def _query_gp(self, state: GroupState) -> FetchOutcome:
        attempted_at = self.now()
        attempted = state.model_copy(update={"last_attempt_at": attempted_at, "last_status": None})
        # Recorded first: Space-Track counts a query even if we never see the answer.
        self.store.put(GP_SUBJECT, attempted)
        response = self._send("GET", GP_QUERY)
        status = response.status_code
        attempted = attempted.model_copy(update={"last_status": status})

        if status >= HTTP_SERVER_ERROR:
            self.store.put(GP_SUBJECT, attempted)
            raise TransientError(f"Space-Track server error HTTP {status}")
        error = _error_message(response)
        if status != HTTP_OK or error is not None:
            reason = f"HTTP {status} at {attempted_at:%FT%TZ}" + (f": {error}" if error else "")
            self.store.put(GP_SUBJECT, attempted.model_copy(update={"blocked_reason": reason}))
            raise SourceRefusedError(SOURCE, GP_SUBJECT, status, GP_QUERY, error or "")

        self.store.put(GP_SUBJECT, attempted.model_copy(update={"last_success_at": attempted_at}))
        url = f"{self.settings.base_url}{GP_QUERY}"
        return Fetched(GP_SUBJECT, url, response.content, attempted_at, None, None)

    def _query_history(self, query: HistoryQuery) -> Fetched:
        sent_at = self.now()
        response = self._send("GET", query.path)
        status = response.status_code
        if status >= HTTP_SERVER_ERROR:
            raise TransientError(f"Space-Track server error HTTP {status}")
        if status == HTTP_UNAUTHORIZED:  # e.g. the laptop slept through the session
            raise TransientError("the Space-Track session expired")
        error = _error_message(response)
        if status != HTTP_OK or error is not None:
            reason = f"HTTP {status} at {sent_at:%FT%TZ}" + (f": {error}" if error else "")
            self._block(HISTORY_SUBJECT, reason)
            raise SourceRefusedError(SOURCE, HISTORY_SUBJECT, status, query.path, error or "")
        url = f"{self.settings.base_url}{query.path}"
        return Fetched(HISTORY_SUBJECT, url, response.content, sent_at, None, None)

    def _send(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        self._wait_for_minute_budget()
        self.store.record_request(self.now())
        try:
            return self.http.request(method, path, **kwargs)  # type: ignore[arg-type]
        except httpx.TransportError as exc:
            raise TransientError(f"no response from Space-Track for {path}: {exc}") from exc

    # ------------------------------------------------------------------ pacing

    def _wait_for_minute_budget(self) -> None:
        now = self.now()
        recent = sorted(self.store.requests_since(now - timedelta(minutes=1)))
        if len(recent) >= PER_MINUTE:
            wait = (recent[len(recent) - PER_MINUTE] + timedelta(minutes=1) - now).total_seconds()
            self.sleep(max(wait, 0.0) + 1.0)

    def _avoid_forbidden_minutes(self) -> None:
        now = self.now()
        if now.minute in FORBIDDEN_MINUTES:
            target = (now + timedelta(minutes=2 if now.minute == LAST_MINUTE else 1)).replace(
                second=5, microsecond=0
            )
            self.sleep((target - now).total_seconds())

    def _block(self, subject: str, reason: str) -> None:
        state = self.store.get(subject)
        self.store.put(subject, state.model_copy(update={"blocked_reason": reason}))


def _error_message(response: httpx.Response) -> str | None:
    """Space-Track sometimes reports violations as a JSON object inside an HTTP 200."""
    if not response.content.lstrip().startswith(b"{"):
        return None
    try:
        payload = json.loads(response.content)
    except ValueError:
        return "unreadable response"
    if isinstance(payload, dict):
        return str(payload.get("error") or payload)
    return None


def unblock(store: StateStore, subject: str = GP_SUBJECT) -> GroupState:
    """Clear a block after a human has reviewed it. Keeps the attempt time."""
    state = store.get(subject).model_copy(update={"blocked_reason": None})
    store.put(subject, state)
    return state


def unblock_history(store: StateStore) -> GroupState:
    return unblock(store, HISTORY_SUBJECT)


def block_after_account_refusal(live: StateStore, exc: Exception) -> None:
    """Stop the scheduled catalog too when Space-Track refused the account, not just one query."""
    if isinstance(exc, SourceRefusedError) and exc.status in ACCOUNT_REFUSALS:
        state = live.get(GP_SUBJECT)
        reason = f"history backfill refused: {exc}"
        live.put(GP_SUBJECT, state.model_copy(update={"blocked_reason": reason}))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest.spacetrack", description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="download the full GP catalog (respects all limits)")
    fetch.add_argument("--out", type=Path, required=True)
    sub.add_parser("status", help="show state")
    sub.add_parser("unblock", help="clear a block after human review")
    args = parser.parse_args(argv)

    store = StateStore(args.state)
    if args.command == "status":
        print(store.load().model_dump_json(indent=2))
        return 0
    if args.command == "unblock":
        unblock(store)
        print("Space-Track unblocked")
        return 0

    try:
        outcome = SpaceTrackClient(SpaceTrackSettings(), store).fetch_gp()
    except (SourceBlockedError, SourceRefusedError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except TransientError as exc:
        print(f"TRANSIENT: {exc}", file=sys.stderr)
        return 3

    if isinstance(outcome, Fetched):
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(outcome.body)
        print(f"fetched {outcome.group}: {len(outcome.body)} bytes -> {args.out}")
    elif isinstance(outcome, Skipped):
        print(f"skipped: {outcome.reason}; next at {outcome.next_allowed_at:%FT%TZ}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
