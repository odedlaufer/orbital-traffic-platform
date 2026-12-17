"""Polite CelesTrak GP client (FR-CAT1, docs/data-sources.md).

Rules enforced here, not left to the caller:

- At most one download per group per update cycle (~2 h), and of the SATCAT per day; calls
  inside the window make no request at all.
- Conditional requests (If-None-Match / If-Modified-Since) when CelesTrak sent validators.
- Any non-200/304 response blocks the group until a human runs `unblock`; nothing retries it.
- Network failures (no HTTP response) raise `TransientError`; the orchestrator may back off and
  retry those.

Per-group state survives restarts in a JSON file (default `data/state/celestrak.json`).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ingest.sources import (
    Fetched,
    FetchOutcome,
    GroupState,
    NotModified,
    Skipped,
    SourceBlockedError,
    SourceRefusedError,
    SourceState,
    StateStore,
    TransientError,
)

__all__ = [
    "BASE_URL",
    "DEFAULT_STATE_PATH",
    "SATCAT_SUBJECT",
    "SATCAT_URL",
    "USER_AGENT",
    "CelesTrakClient",
    "FetchOutcome",
    "Fetched",
    "GroupState",
    "NotModified",
    "Skipped",
    "SourceBlockedError",
    "SourceRefusedError",
    "SourceState",
    "StateStore",
    "TransientError",
    "unblock",
]

BASE_URL = "https://celestrak.org/NORAD/elements/gp.php"
SATCAT_URL = "https://celestrak.org/pub/satcat.csv"
SATCAT_SUBJECT = "satcat"
SATCAT_INTERVAL = timedelta(days=1)
SOCRATES_URL = "https://celestrak.org/SOCRATES/sort-minRange.csv"
SOCRATES_SUBJECT = "socrates"
SOCRATES_INTERVAL = timedelta(hours=12)  # a new report comes every 14 hours or more
USER_AGENT = (
    "orbital-traffic-platform/0.1 (+https://github.com/odedlaufer/orbital-traffic-platform)"
)
UPDATE_CYCLE = timedelta(hours=2)
SCHEDULE_TOLERANCE = timedelta(minutes=2)
DEFAULT_STATE_PATH = Path("data/state/celestrak.json")
HTTP_OK = 200
HTTP_NOT_MODIFIED = 304


def group_url(group: str) -> str:
    return str(httpx.URL(BASE_URL, params={"GROUP": group, "FORMAT": "json"}))


class CelesTrakClient:
    def __init__(
        self,
        store: StateStore,
        *,
        http: httpx.Client | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        update_cycle: timedelta = UPDATE_CYCLE,
        tolerance: timedelta = SCHEDULE_TOLERANCE,
    ) -> None:
        self.store = store
        self.http = http or httpx.Client(timeout=60.0, follow_redirects=False)
        self.now = now
        self.tolerance = tolerance
        self.min_interval = update_cycle - tolerance

    def fetch_group(self, group: str) -> FetchOutcome:
        """One GP group as OMM JSON, at most once per update cycle (~2 h)."""
        return self.fetch(group, group_url(group), self.min_interval)

    def fetch_satcat(self) -> FetchOutcome:
        """The full SATCAT as CSV (6-digit safe), at most once per day (FR-CAT5)."""
        return self.fetch(SATCAT_SUBJECT, SATCAT_URL, SATCAT_INTERVAL - self.tolerance)

    def fetch_socrates(self) -> FetchOutcome:
        """The newest SOCRATES Plus report as CSV, at most once per report."""
        return self.fetch(SOCRATES_SUBJECT, SOCRATES_URL, SOCRATES_INTERVAL - self.tolerance)

    def fetch(self, group: str, url: str, min_interval: timedelta) -> FetchOutcome:
        """Polite GET of one CelesTrak resource; see the module docstring for the rules."""
        state = self.store.get(group)
        if state.blocked_reason:
            raise SourceBlockedError(
                f"group {group!r} is blocked ({state.blocked_reason}); review, then run "
                f"`python -m ingest.celestrak unblock {group}`"
            )

        now = self.now()
        if state.last_attempt_at and now - state.last_attempt_at < min_interval:
            next_allowed = state.last_attempt_at + min_interval
            return Skipped(group, "already requested in this update cycle", next_allowed)

        headers = {"User-Agent": USER_AGENT}
        if state.etag:
            headers["If-None-Match"] = state.etag
        if state.last_modified:
            headers["If-Modified-Since"] = state.last_modified

        try:
            response = self.http.get(url, headers=headers)
        except httpx.TransportError as exc:
            raise TransientError(f"no response from CelesTrak for {group!r}: {exc}") from exc

        status = response.status_code
        attempted = state.model_copy(update={"last_attempt_at": now, "last_status": status})

        if status == HTTP_NOT_MODIFIED:
            self.store.put(group, attempted)
            return NotModified(group, now)

        if status != HTTP_OK:
            self.store.put(
                group,
                attempted.model_copy(update={"blocked_reason": f"HTTP {status} at {now:%FT%TZ}"}),
            )
            raise SourceRefusedError("CelesTrak", group, status, url)

        etag = response.headers.get("ETag")
        last_modified = response.headers.get("Last-Modified")
        self.store.put(
            group,
            attempted.model_copy(
                update={"last_success_at": now, "etag": etag, "last_modified": last_modified}
            ),
        )
        return Fetched(group, url, response.content, now, etag, last_modified)


def unblock(store: StateStore, group: str) -> GroupState:
    """Clear a block after a human has reviewed the refusal. Keeps the attempt time."""
    state = store.get(group).model_copy(update={"blocked_reason": None})
    store.put(group, state)
    return state


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest.celestrak", description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="download one group, or `satcat` (respects all limits)")
    fetch.add_argument("group")
    fetch.add_argument("--out", type=Path, required=True)
    sub.add_parser("status", help="show per-group state")
    unblock_cmd = sub.add_parser("unblock", help="clear a block after human review")
    unblock_cmd.add_argument("group")
    args = parser.parse_args(argv)

    store = StateStore(args.state)
    if args.command == "status":
        print(store.load().model_dump_json(indent=2))
        return 0
    if args.command == "unblock":
        unblock(store, args.group)
        print(f"group {args.group} unblocked")
        return 0

    try:
        client = CelesTrakClient(store)
        outcome = (
            client.fetch_satcat()
            if args.group == SATCAT_SUBJECT
            else client.fetch_group(args.group)
        )
    except (SourceBlockedError, SourceRefusedError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except TransientError as exc:
        print(f"TRANSIENT: {exc}", file=sys.stderr)
        return 3

    match outcome:
        case Fetched():
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(outcome.body)
            print(
                f"fetched {outcome.group}: {len(outcome.body)} bytes -> {args.out} "
                f"(etag={outcome.etag is not None}, last_modified={outcome.last_modified})"
            )
        case NotModified():
            print(f"not modified: {outcome.group}")
        case Skipped():
            next_at = f"{outcome.next_allowed_at:%FT%TZ}"
            print(f"skipped {outcome.group}: {outcome.reason}; next at {next_at}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
