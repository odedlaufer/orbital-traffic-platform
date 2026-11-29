"""Polite CelesTrak GP client (FR-CAT1, docs/data-sources.md).

Rules enforced here, not left to the caller:

- At most one download per group per update cycle (~2 h); calls inside the window make no
  request at all.
- Conditional requests (If-None-Match / If-Modified-Since) when CelesTrak sent validators.
- Any non-200/304 response blocks the group until a human runs `unblock`; nothing retries it.
- Network failures (no HTTP response) raise `TransientError`; the orchestrator may back off and
  retry those.

Per-group state survives restarts in a JSON file (default `data/state/celestrak.json`).
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict

BASE_URL = "https://celestrak.org/NORAD/elements/gp.php"
USER_AGENT = (
    "orbital-traffic-platform/0.1 (+https://github.com/odedlaufer/orbital-traffic-platform)"
)
UPDATE_CYCLE = timedelta(hours=2)
SCHEDULE_TOLERANCE = timedelta(minutes=2)
DEFAULT_STATE_PATH = Path("data/state/celestrak.json")
HTTP_OK = 200
HTTP_NOT_MODIFIED = 304


class GroupState(BaseModel):
    """What we remember about one group between runs."""

    model_config = ConfigDict(frozen=True)

    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    blocked_reason: str | None = None


class SourceState(BaseModel):
    groups: dict[str, GroupState] = {}


class StateStore:
    """JSON-file state, written atomically so a crash never leaves a half-written file."""

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self.path = path

    def load(self) -> SourceState:
        if not self.path.exists():
            return SourceState()
        return SourceState.model_validate_json(self.path.read_text())

    def get(self, group: str) -> GroupState:
        return self.load().groups.get(group, GroupState())

    def put(self, group: str, state: GroupState) -> None:
        current = self.load()
        updated = SourceState(groups={**current.groups, group: state})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".celestrak-", suffix=".json")
        with os.fdopen(fd, "w") as handle:
            handle.write(updated.model_dump_json(indent=2))
        Path(tmp).replace(self.path)


class SourceBlockedError(RuntimeError):
    """The group is blocked after a refusal; a human must review and unblock it."""


class SourceRefusedError(RuntimeError):
    """CelesTrak answered with a non-200/304 status; the group is now blocked."""

    def __init__(self, group: str, status: int, url: str) -> None:
        super().__init__(f"CelesTrak refused group {group!r}: HTTP {status} for {url}")
        self.group = group
        self.status = status


class TransientError(RuntimeError):
    """No HTTP response (timeout, DNS, connection); safe to retry with backoff."""


@dataclass(frozen=True)
class Fetched:
    group: str
    url: str
    body: bytes
    fetched_at: datetime
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True)
class NotModified:
    group: str
    fetched_at: datetime


@dataclass(frozen=True)
class Skipped:
    group: str
    reason: str
    next_allowed_at: datetime


FetchOutcome = Fetched | NotModified | Skipped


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
        self.min_interval = update_cycle - tolerance

    def fetch_group(self, group: str) -> FetchOutcome:
        state = self.store.get(group)
        if state.blocked_reason:
            raise SourceBlockedError(
                f"group {group!r} is blocked ({state.blocked_reason}); review, then run "
                f"`python -m ingest.celestrak unblock {group}`"
            )

        now = self.now()
        if state.last_attempt_at and now - state.last_attempt_at < self.min_interval:
            next_allowed = state.last_attempt_at + self.min_interval
            return Skipped(group, "already requested in this update cycle", next_allowed)

        url = group_url(group)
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
            raise SourceRefusedError(group, status, url)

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
    fetch = sub.add_parser("fetch", help="download one group (respects all limits)")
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
        outcome = CelesTrakClient(store).fetch_group(args.group)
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
