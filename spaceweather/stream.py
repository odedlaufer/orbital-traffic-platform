"""Space weather rows on NATS JetStream (stream `SPACE_WEATHER`).

One message per row on `sw.{product}`, rejected rows with the reason on `dlq.sw.{product}`.

JetStream drops a message whose id it has seen. The id of a row holds the version of the file, so
sending a file again after an error adds nothing, but a value that is corrected and later changed
back gets through. When the poller restarts it sends the last 24 hours once more; storing them is
an upsert. The id of a rejected row is its content, so it is reported once.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass

from nats.js.api import StorageType, StreamConfig
from nats.js.client import JetStreamContext
from nats.js.errors import NotFoundError

from spaceweather.swpc import Product, Rejected, Row

DUPLICATE_WINDOW_S = 26 * 3600.0  # longer than the 24 hours that the files go back
MAX_AGE_S = 90 * 24 * 3600.0
PUBLISHED_AT_ONCE = 200


@dataclass(frozen=True)
class Channel:
    """Names of the stream; tests use their own."""

    stream: str = "SPACE_WEATHER"
    prefix: str = "sw"

    def subject(self, product: Product) -> str:
        return f"{self.prefix}.{product.name}"

    @property
    def rows(self) -> str:
        return f"{self.prefix}.>"

    @property
    def rejected(self) -> str:
        return f"dlq.{self.prefix}"

    def config(self) -> StreamConfig:
        return StreamConfig(
            name=self.stream,
            subjects=[self.rows, f"{self.rejected}.>"],
            storage=StorageType.FILE,
            duplicate_window=DUPLICATE_WINDOW_S,
            max_age=MAX_AGE_S,
        )


@dataclass(frozen=True)
class Message:
    subject: str
    body: bytes
    id: str


async def ensure_stream(js: JetStreamContext, channel: Channel) -> None:
    """Create the stream, or bring its config up to date."""
    try:
        await js.stream_info(channel.stream)
    except NotFoundError:
        await js.add_stream(channel.config())
    else:
        await js.update_stream(channel.config())


def row_message(channel: Channel, product: Product, row: Row, published_at: str) -> Message:
    """`published_at` is when SWPC wrote the file."""
    return _message(channel.subject(product), {"row": row, "published_at": published_at})


def rejected_message(channel: Channel, product: Product, rejected: Rejected) -> Message:
    return _message(
        f"{channel.rejected}.{product.name}",
        {"reason": rejected.reason, "record": rejected.record},
    )


def _message(subject: str, content: Row) -> Message:
    body = json.dumps(content, sort_keys=True).encode()
    return Message(subject, body, f"{subject}:{hashlib.sha256(body).hexdigest()[:24]}")


async def send(js: JetStreamContext, channel: Channel, messages: Sequence[Message]) -> int:
    """Publish and wait until all are stored; returns how many were new to the stream."""
    new = 0
    for start in range(0, len(messages), PUBLISHED_AT_ONCE):
        acks = await asyncio.gather(
            *(
                js.publish(
                    message.subject,
                    message.body,
                    stream=channel.stream,
                    headers={"Nats-Msg-Id": message.id},
                )
                for message in messages[start : start + PUBLISHED_AT_ONCE]
            )
        )
        new += sum(not ack.duplicate for ack in acks)
    return new
