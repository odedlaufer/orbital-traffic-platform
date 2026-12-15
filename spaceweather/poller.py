"""Reads the SWPC products once a minute and publishes new and corrected rows (FR-SW1).

A service of the `stream` profile. Rules from docs/data-sources.md, enforced here: one request per
product per minute, only for files that changed, and no retry after an error before the next minute.
The files go back 24 hours, so after an interruption the next request brings what was missed.

A file counts as read only once its rows are stored in NATS. Until then it is requested again in
full, so nothing is lost while NATS is down.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
import nats
import nats.errors
import nats.js.errors

from ingest.celestrak import USER_AGENT
from spaceweather.stream import (
    Channel,
    Message,
    ensure_stream,
    rejected_message,
    row_message,
    send,
)
from spaceweather.swpc import PRODUCTS, FormatError, Product, Row, parse
from validate.events import NatsSettings

log = logging.getLogger("spaceweather.poller")

INTERVAL_S = 60.0
TIMEOUT_S = 30.0

type Send = Callable[[Sequence[Message]], Awaitable[int]]


@dataclass
class Seen:
    """What was published from the current version of a file."""

    etag: str | None = None
    rows: dict[tuple[str, str], Row] = field(default_factory=dict)
    rejected: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Poll:
    status: str  # "new", "unchanged", or why this minute was skipped
    new: int = 0
    rejected: int = 0


class Poller:
    def __init__(
        self,
        http: httpx.AsyncClient,
        publish: Send,
        *,
        channel: Channel | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.http = http
        self.publish = publish
        self.channel = channel or Channel()
        self.now = now
        self.seen = {product.name: Seen() for product in PRODUCTS}

    async def poll(self, product: Product) -> Poll:
        """One request; publishes the rows that are new or differ from what was sent before."""
        seen = self.seen[product.name]
        headers = {"User-Agent": USER_AGENT}
        if seen.etag:
            headers["If-None-Match"] = seen.etag
        try:
            response = await self.http.get(product.url, headers=headers)
        except httpx.TransportError as exc:
            return Poll(f"no response ({type(exc).__name__})")
        if response.status_code == httpx.codes.NOT_MODIFIED:
            return Poll("unchanged")
        if response.status_code != httpx.codes.OK:
            return Poll(f"HTTP {response.status_code}")

        try:
            parsed = parse(product, response.content, self.now())
        except FormatError as exc:
            return Poll(str(exc))
        rows = {(row["source"], row["ts"]): row for row in parsed.rows}
        fresh = [row for key, row in rows.items() if seen.rows.get(key) != row]
        bad = [rejected_message(self.channel, product, rejected) for rejected in parsed.rejected]
        fresh_bad = [message for message in bad if message.id not in seen.rejected]
        published_at = _modified(response) or self.now().isoformat()
        messages = [row_message(self.channel, product, row, published_at) for row in fresh]
        try:
            await self.publish([*messages, *fresh_bad])
        except (nats.errors.Error, nats.js.errors.Error, TimeoutError) as exc:
            return Poll(f"NATS not available ({type(exc).__name__})")
        self.seen[product.name] = Seen(
            etag=response.headers.get("ETag"), rows=rows, rejected={message.id for message in bad}
        )
        return Poll("new" if messages else "unchanged", len(fresh), len(fresh_bad))

    async def poll_all(self) -> dict[str, Poll]:
        polls = await asyncio.gather(*(self.poll(product) for product in PRODUCTS))
        return {product.name: poll for product, poll in zip(PRODUCTS, polls, strict=True)}


def _modified(response: httpx.Response) -> str | None:
    header = response.headers.get("Last-Modified")
    return parsedate_to_datetime(header).astimezone(UTC).isoformat() if header else None


def report(polls: dict[str, Poll]) -> None:
    """One line per minute with news, and a warning for every product that was skipped."""
    for name, poll in polls.items():
        if poll.status not in {"new", "unchanged"}:
            log.warning("%s skipped: %s", name, poll.status)
        if poll.rejected:
            log.warning("%s: %d rows rejected", name, poll.rejected)
    news = [f"{name} {poll.new}" for name, poll in polls.items() if poll.new]
    if news:
        log.info("new rows: %s", ", ".join(news))


async def run(cycles: int | None = None) -> None:
    channel = Channel()
    connection = await nats.connect(NatsSettings().url, max_reconnect_attempts=-1)
    js = connection.jetstream()
    await ensure_stream(js, channel)
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as http:
        poller = Poller(http, lambda messages: send(js, channel, messages))
        while cycles is None or cycles > 0:
            started = time.monotonic()
            report(await poller.poll_all())
            cycles = None if cycles is None else cycles - 1
            if cycles != 0:
                await asyncio.sleep(max(0.0, started + INTERVAL_S - time.monotonic()))
    await connection.drain()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m spaceweather.poller", description=__doc__)
    parser.add_argument("--once", action="store_true", help="read every product once and stop")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run(cycles=1 if args.once else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
