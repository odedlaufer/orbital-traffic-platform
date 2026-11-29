"""catalog.merged on the real NATS JetStream (compose `stream` profile)."""

from __future__ import annotations

import asyncio
import uuid

import nats
import pytest

from validate.events import STREAM, CatalogMerged, NatsSettings, emit

pytestmark = pytest.mark.integration


def event(run_id: str) -> CatalogMerged:
    return CatalogMerged(
        run_id=run_id,
        repository="test",
        branch=run_id,
        merge_commit=f"commit-{run_id}",
        merged_at="2026-11-29T10:00:00+00:00",
        checks="4 checks, 0 blocking failures, 0 warnings",
        report=f"_reports/validation/{run_id}.json",
    )


async def read(seq: int) -> CatalogMerged:
    connection = await nats.connect(NatsSettings().url)
    try:
        message = await connection.jetstream().get_msg(STREAM, seq=seq)
        assert message.data is not None
        return CatalogMerged.from_json(message.data)
    finally:
        await connection.drain()


def test_event_is_stored_and_deduplicated_per_run() -> None:
    sent = event(f"test-{uuid.uuid4().hex[:8]}")

    first = emit(sent)
    second = emit(sent)

    assert first.stream == STREAM
    assert not first.duplicate
    assert second.duplicate
    assert second.seq == first.seq
    assert asyncio.run(read(first.seq)) == sent
