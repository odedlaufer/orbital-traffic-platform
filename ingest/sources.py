"""Shared building blocks for polite source clients (CelesTrak, Space-Track).

- outcome types: `Fetched`, `NotModified`, `Skipped`;
- refusal and transient errors;
- `StateStore`: per-source JSON state (per-subject attempts, validators, blocks, and a log of
  recent requests for rate limiting), written atomically so a crash never leaves a broken file.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class GroupState(BaseModel):
    """What we remember about one subject (group or query) between runs."""

    model_config = ConfigDict(frozen=True)

    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    blocked_reason: str | None = None


class SourceState(BaseModel):
    groups: dict[str, GroupState] = {}
    requests: list[datetime] = []


class StateStore:
    """JSON-file state, written atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> SourceState:
        if not self.path.exists():
            return SourceState()
        return SourceState.model_validate_json(self.path.read_text())

    def get(self, group: str) -> GroupState:
        return self.load().groups.get(group, GroupState())

    def put(self, group: str, state: GroupState) -> None:
        current = self.load()
        self._write(current.model_copy(update={"groups": {**current.groups, group: state}}))

    def record_request(self, at: datetime, keep: timedelta = timedelta(hours=1)) -> None:
        """Log one outgoing request; entries older than `keep` are dropped."""
        current = self.load()
        recent = [t for t in current.requests if at - t < keep]
        self._write(current.model_copy(update={"requests": [*recent, at]}))

    def requests_since(self, since: datetime) -> list[datetime]:
        return [t for t in self.load().requests if t > since]

    def _write(self, state: SourceState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".json")
        with os.fdopen(fd, "w") as handle:
            handle.write(state.model_dump_json(indent=2))
        Path(tmp).replace(self.path)


class SourceBlockedError(RuntimeError):
    """The subject is blocked after a refusal; a human must review and unblock it."""


class SourceRefusedError(RuntimeError):
    """The source answered with a refusal; the subject is now blocked."""

    def __init__(self, source: str, group: str, status: int, url: str, detail: str = "") -> None:
        suffix = f" ({detail})" if detail else ""
        super().__init__(f"{source} refused {group!r}: HTTP {status} for {url}{suffix}")
        self.source = source
        self.group = group
        self.status = status


class TransientError(RuntimeError):
    """No usable response (timeout, connection, server error); safe to retry later."""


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
