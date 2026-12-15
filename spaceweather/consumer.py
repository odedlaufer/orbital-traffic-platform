"""Writes space weather rows from NATS to QuestDB (FR-SW2).

A service of the `stream` profile. Messages are acknowledged after QuestDB has stored them, so
they wait in NATS while QuestDB is down and are delivered again after a crash. Writing is an
upsert, which makes a second delivery harmless (CH-5).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Sequence

import httpx
import nats
import nats.errors
from nats.aio.msg import Msg
from nats.js.api import ConsumerConfig
from nats.js.client import JetStreamContext
from questdb import QuestDBError

from spaceweather.store import Store
from spaceweather.stream import Channel, ensure_stream
from spaceweather.swpc import PRODUCTS, Row
from validate.events import NatsSettings

log = logging.getLogger("spaceweather.consumer")

DURABLE = "questdb"
BATCH = 1_000
WAIT_S = 5.0
RETRY_S = 10.0
ACK_WAIT_S = 120.0


def decode(channel: Channel, message: Msg) -> tuple[str, Row]:
    """(table, row) of one message."""
    [product] = [p for p in PRODUCTS if channel.subject(p) == message.subject]
    content = json.loads(message.data)
    return product.table, content["row"] | {"published_at": content["published_at"]}


async def subscribe(js: JetStreamContext, channel: Channel) -> JetStreamContext.PullSubscription:
    await ensure_stream(js, channel)
    return await js.pull_subscribe(
        channel.rows,
        durable=DURABLE,
        stream=channel.stream,
        config=ConsumerConfig(ack_wait=ACK_WAIT_S, max_ack_pending=5 * BATCH),
    )


async def consume_batch(
    subscription: JetStreamContext.PullSubscription,
    channel: Channel,
    store: Store,
    wait_s: float = WAIT_S,
) -> int:
    """Store what arrives within `wait_s` and acknowledge it; 0 if there was nothing to do."""
    try:
        messages = await subscription.fetch(BATCH, timeout=wait_s)
    except (nats.errors.TimeoutError, TimeoutError):
        return 0
    rows: list[tuple[str, Row]] = []
    readable: list[Msg] = []
    for message in messages:
        try:
            rows.append(decode(channel, message))
            readable.append(message)
        except (KeyError, TypeError, ValueError):
            log.error("dropped a message on %s that cannot be read", message.subject)
            await message.term()
    try:
        await asyncio.to_thread(store.write, rows)
    except Exception:
        await asyncio.gather(*(message.nak() for message in readable))  # deliver them again soon
        raise
    await asyncio.gather(*(message.ack() for message in readable))
    return len(rows)


async def run() -> None:
    channel, store = Channel(), Store()
    connection = await nats.connect(NatsSettings().url, max_reconnect_attempts=-1)
    store.create_tables()
    subscription = await subscribe(connection.jetstream(), channel)
    while True:
        try:
            if stored := await consume_batch(subscription, channel, store):
                log.info("stored %d rows", stored)
        except (QuestDBError, httpx.TransportError, nats.errors.Error) as exc:
            log.warning("waiting %.0f s: %s", RETRY_S, exc)
            await asyncio.sleep(RETRY_S)


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m spaceweather.consumer", description=__doc__).parse_args(
        argv
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
