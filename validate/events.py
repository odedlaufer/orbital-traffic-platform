"""`catalog.merged` events on NATS JetStream (FR-WAP2, FR-SCR1).

After an ingest branch is merged into main, one event announces the merge commit so that
screening can read exactly that commit (FR-WAP4). Events go to the `CATALOG` stream (file
storage, replayable). Each event carries the message id `catalog.merged:{run_id}`; JetStream
drops duplicates within the stream's duplicate window, so re-emitting after a crash or a retry
never triggers screening twice.

If the merge succeeded but the event could not be sent, re-emit it from the merge commit
metadata with `python -m validate.events emit --run-id ...`.

Consumers must act only on events for the repository they serve: integration tests emit events
for throwaway repositories on the same subject.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass

import lakefs
import nats
from nats.js.api import StorageType, StreamConfig
from nats.js.client import JetStreamContext
from nats.js.errors import NotFoundError
from pydantic_settings import BaseSettings, SettingsConfigDict

from ingest.lake import LakeSettings, ensure_repository, make_client

STREAM = "CATALOG"
SUBJECT = "catalog.merged"
DUPLICATE_WINDOW_S = 24 * 3600.0
MAX_AGE_S = 90 * 24 * 3600.0


class NatsSettings(BaseSettings):
    """NATS connection (env prefix `NATS_`)."""

    model_config = SettingsConfigDict(
        env_prefix="NATS_", env_file=".env", extra="ignore", frozen=True
    )

    url: str = "nats://127.0.0.1:4222"


@dataclass(frozen=True)
class CatalogMerged:
    run_id: str
    repository: str
    branch: str
    merge_commit: str
    merged_at: str
    checks: str
    report: str

    @property
    def msg_id(self) -> str:
        return f"{SUBJECT}:{self.run_id}"

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), sort_keys=True).encode()

    @classmethod
    def from_json(cls, data: bytes) -> CatalogMerged:
        return cls(**json.loads(data))


@dataclass(frozen=True)
class Emitted:
    stream: str
    seq: int
    duplicate: bool


def stream_config() -> StreamConfig:
    return StreamConfig(
        name=STREAM,
        subjects=["catalog.>"],
        storage=StorageType.FILE,
        duplicate_window=DUPLICATE_WINDOW_S,
        max_age=MAX_AGE_S,
    )


async def ensure_stream(js: JetStreamContext) -> None:
    """Create the CATALOG stream, or bring its config up to date."""
    try:
        await js.stream_info(STREAM)
    except NotFoundError:
        await js.add_stream(stream_config())
    else:
        await js.update_stream(stream_config())


async def emit_async(event: CatalogMerged, settings: NatsSettings) -> Emitted:
    connection = await nats.connect(settings.url, connect_timeout=5, max_reconnect_attempts=2)
    try:
        js = connection.jetstream()
        await ensure_stream(js)
        ack = await js.publish(
            SUBJECT, event.to_json(), stream=STREAM, headers={"Nats-Msg-Id": event.msg_id}
        )
        return Emitted(stream=ack.stream, seq=ack.seq, duplicate=bool(ack.duplicate))
    finally:
        await connection.drain()


def emit(event: CatalogMerged, settings: NatsSettings | None = None) -> Emitted:
    """Publish one `catalog.merged` event (idempotent per run id)."""
    return asyncio.run(emit_async(event, settings or NatsSettings()))


def event_for_run(repo: lakefs.Repository, run_id: str, *, max_commits: int = 200) -> CatalogMerged:
    """Rebuild the event for `run_id` from its merge commit on main."""
    for commit in repo.branch("main").log(max_amount=max_commits):
        metadata = commit.metadata or {}
        if metadata.get("run_id") == run_id and "report" in metadata:
            return CatalogMerged(
                run_id=run_id,
                repository=repo.id,
                branch=run_id,
                merge_commit=commit.id,
                merged_at=str(commit.creation_date),
                checks=metadata.get("checks", ""),
                report=metadata["report"],
            )
    raise LookupError(f"no merge commit for {run_id!r} in the last {max_commits} commits")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validate.events", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    emit_cmd = sub.add_parser("emit", help="re-emit catalog.merged for a merged run")
    emit_cmd.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    event = event_for_run(repo, args.run_id)
    emitted = emit(event)
    state = "duplicate (already emitted)" if emitted.duplicate else "emitted"
    print(f"{SUBJECT} {event.run_id}: {state} as {emitted.stream} seq {emitted.seq}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
