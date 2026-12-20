"""Space weather through the real NATS and QuestDB, on a stream and tables of the test."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import nats
import pytest

from spaceweather.consumer import consume_batch, subscribe
from spaceweather.gaps import coverage
from spaceweather.history import load, summary
from spaceweather.status import current, health, past_week
from spaceweather.store import SCHEMA, Store
from spaceweather.stream import Channel, Message, ensure_stream, rejected_message, row_message, send
from spaceweather.swpc import ALERTS, KP, MAG, PLASMA, Rejected
from tests.test_space_weather_history import KP_FILE, omni_line
from validate.events import NatsSettings

pytestmark = pytest.mark.integration

WAIT_S = 0.5
NOW = datetime.now(UTC).replace(second=0, microsecond=0)


@pytest.fixture
def store() -> Iterator[Store]:
    test_store = Store(table_prefix=f"test_{uuid.uuid4().hex[:8]}_")
    test_store.create_tables()
    yield test_store
    for name in SCHEMA:
        test_store.query(f"DROP TABLE {test_store.table(name)}")


@pytest.fixture
def channel() -> Iterator[Channel]:
    name = f"test-{uuid.uuid4().hex[:8]}"
    yield Channel(stream=name, prefix=name)

    async def delete() -> None:
        connection = await nats.connect(NatsSettings().url)
        await connection.jetstream().delete_stream(name)
        await connection.close()

    asyncio.run(delete())


def plasma(minutes_ago: int, speed: float | None, source: str = "SOLAR1") -> dict[str, Any]:
    return {
        "ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "source": source,
        "speed": speed,
        "density": 1.5,
        "temperature": 1e5,
        "active": source == "SOLAR1",
        "quality": 0,
    }


def message(channel: Channel, row: dict[str, Any], version: int = 0) -> Message:
    return row_message(channel, PLASMA, row, (NOW + timedelta(seconds=version)).isoformat())


async def through(channel: Channel, store: Store, messages: list[Message]) -> tuple[int, int]:
    """Send, then store everything; returns (new in the stream, stored)."""
    connection = await nats.connect(NatsSettings().url)
    js = connection.jetstream()
    await ensure_stream(js, channel)
    new = await send(js, channel, messages)
    subscription = await subscribe(js, channel)
    stored = 0
    while stored < new and (batch := await consume_batch(subscription, channel, store, WAIT_S)):
        stored += batch
    await connection.close()
    return new, stored


def wait_for(store: Store, sql: str, expected: list[dict[str, Any]]) -> None:
    """Writes become visible a moment after they are stored."""
    for _ in range(50):
        if (rows := store.query(sql)) == expected:
            return
        time.sleep(0.1)
    assert rows == expected


def test_correction_replaces_the_row(channel: Channel, store: Store) -> None:
    sql = f"SELECT source, speed FROM {store.table('solar_wind_plasma')} ORDER BY source"
    first = [message(channel, plasma(10, 400.0)), message(channel, plasma(10, 450.0, "ACE"))]

    assert asyncio.run(through(channel, store, first)) == (2, 2)
    wait_for(store, sql, [{"source": "ACE", "speed": 450.0}, {"source": "SOLAR1", "speed": 400.0}])
    assert asyncio.run(through(channel, store, first)) == (0, 0), "known to the stream"

    corrected = [message(channel, plasma(10, 410.5), version=1)]
    assert asyncio.run(through(channel, store, corrected)) == (1, 1)
    wait_for(store, sql, [{"source": "ACE", "speed": 450.0}, {"source": "SOLAR1", "speed": 410.5}])


def test_rows_wait_in_nats_until_they_are_stored(
    channel: Channel, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = store.table("solar_wind_plasma")

    async def scenario() -> int:
        connection = await nats.connect(NatsSettings().url)
        js = connection.jetstream()
        subscription = await subscribe(js, channel)
        await send(js, channel, [message(channel, plasma(m, 400.0)) for m in range(5)])
        with monkeypatch.context() as broken:
            broken.setattr(store, "write", lambda _: (_ for _ in ()).throw(OSError("down")))
            with pytest.raises(OSError, match="down"):
                await consume_batch(subscription, channel, store, WAIT_S)
            assert store.query(f"SELECT count() AS rows FROM {table}") == [{"rows": 0}]
        stored = await consume_batch(subscription, channel, store, WAIT_S)
        await connection.close()
        return stored

    assert asyncio.run(scenario()) == 5
    wait_for(store, f"SELECT count() AS rows FROM {table}", [{"rows": 5}])


@pytest.mark.chaos("CH-5")
def test_consumer_down_for_30_minutes_catches_up_without_duplicates(
    channel: Channel, store: Store
) -> None:
    table = store.table("solar_wind_plasma")
    before = [message(channel, plasma(m, 400.0)) for m in range(35, 40)]
    during = [message(channel, plasma(m, 410.0)) for m in range(30)]  # one row a minute

    async def scenario() -> tuple[int, int, int, float]:
        consumer = await nats.connect(NatsSettings().url)
        subscription = await subscribe(consumer.jetstream(), channel)
        await send(consumer.jetstream(), channel, before)
        first = await consume_batch(subscription, channel, store, WAIT_S)
        await consumer.close()  # the consumer is down

        poller = await nats.connect(NatsSettings().url)
        js = poller.jetstream()
        new = await send(js, channel, before + during)  # the files overlap: earlier rows again
        max_age = (await js.stream_info(channel.stream)).config.max_age or 0.0
        await poller.close()

        back = await nats.connect(NatsSettings().url)  # the consumer is back, same durable name
        subscription = await subscribe(back.jetstream(), channel)
        caught_up = 0
        while batch := await consume_batch(subscription, channel, store, WAIT_S):
            caught_up += batch
        await back.close()
        return first, new, caught_up, max_age

    first, new, caught_up, max_age = asyncio.run(scenario())

    assert (first, new, caught_up) == (5, 30, 30)
    assert max_age >= 30 * 60, (
        "the stream keeps messages for at least the time the consumer is down"
    )
    wait_for(
        store,
        f"SELECT count() AS rows, count_distinct(ts) AS minutes FROM {table}",
        [{"rows": 35, "minutes": 35}],
    )


def test_unreadable_message_does_not_stop_the_others(channel: Channel, store: Store) -> None:
    broken = Message(f"{channel.prefix}.solar_wind.plasma", b"{}", "broken")
    unknown = Message(f"{channel.prefix}.unknown", b"{}", "unknown")
    good = message(channel, plasma(1, 400.0))

    new, stored = asyncio.run(through(channel, store, [broken, unknown, good]))

    assert (new, stored) == (3, 1)


def test_status_of_all_products(channel: Channel, store: Store) -> None:
    published_at = NOW.isoformat()
    ago = {n: (NOW - timedelta(minutes=n)).isoformat() for n in (3, 60, 180)}
    flags = {"active": True, "quality": 0}
    field = {"ts": ago[3], "source": "SOLAR1", "bt": 3.9, "bx_gsm": 1.0, "by_gsm": 2.0} | flags
    kp = {"ts": ago[180], "source": "SWPC", "kp": 5.33, "stations": 8}
    alert = {"ts": ago[60], "source": "K04W", "message": 'Code\nWARNING: it\'s "windy", 100%'}
    messages = [message(channel, plasma(n, 400.0)) for n in range(1500)]
    messages += [
        row_message(channel, MAG, field | {"bz_gsm": None}, published_at),
        row_message(channel, KP, kp, published_at),
        row_message(channel, ALERTS, alert, published_at),
        rejected_message(channel, PLASMA, Rejected("speed 5", {})),
    ]

    new, stored = asyncio.run(through(channel, store, messages))
    assert (new, stored) == (1504, 1503), "rejected rows stay in NATS"
    wait_for(
        store, f"SELECT count() AS rows FROM {store.table('solar_wind_plasma')}", [{"rows": 1500}]
    )

    lines = "\n".join(current(store, NOW) + health(store))
    assert "solar wind   400 km/s, 1.5 protons/cm3, 100000 K (SOLAR1, 0 min ago)" in lines
    assert "mag. field   3.9 nT, Bz ? nT (SOLAR1, 3 min ago)" in lines
    assert "Kp           5.33, G1 storm" in lines
    assert 'WARNING: it\'s "windy", 100%' in lines
    assert "solar_wind_plasma  100.0% of 24 h (SOLAR1 100.0%)" in lines
    assert "solar_wind_mag     0.0% of 24 h (no rows)" in lines


def test_history_is_loaded_once_however_often_it_runs(store: Store, tmp_path: Path) -> None:
    kp_lines = KP_FILE.replace("2024 05 11", "2024 05 10") + KP_FILE
    omni = {2024: omni_line(2024, 132, 1, speed=750.0, dst=-400.0)}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "kp.gfz.de":
            return httpx.Response(200, text=kp_lines)
        year = int(request.url.path[-8:-4])
        return httpx.Response(200, text=omni.get(year, omni_line(year, 1, 0)))

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        for _ in range(2):
            loaded = list(load(store, http, datetime(2026, 12, 15, tzinfo=UTC), tmp_path))
    lines = [line for line, worked in loaded if worked]
    store.settle()

    assert len(lines) == 12
    assert "omni2_2024.dat" in lines[9]
    assert "1 rows, up to 2024-05-11 01h" in lines[9]
    kp = store.query(f"SELECT kp, definitive FROM {store.table('kp_index')} ORDER BY ts")
    assert kp == [
        {"kp": 9.0, "definitive": True},
        {"kp": 9.0, "definitive": True},
        {"kp": 3.667, "definitive": False},
    ]
    [hour] = store.query(f"SELECT speed, density, dst FROM {store.table('solar_wind_hourly')}")
    assert hour == {"speed": 750.0, "density": None, "dst": -400.0}
    assert list(summary(store))[1:] == [
        "  2024: 2",
        "strongest: 2024-05-10 00h Kp 9.00, 2024-05-11 00h Kp 9.00, 2026-12-15 09h Kp 3.67",
    ]


def test_source_that_is_down_does_not_stop_the_other(store: Store, tmp_path: Path) -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host)
        if request.url.host == "kp.gfz.de":
            return httpx.Response(200, text=KP_FILE)
        raise httpx.ConnectError("No route to host")

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        loaded = list(load(store, http, datetime(2026, 12, 15, tzinfo=UTC), tmp_path))

    assert [worked for _, worked in loaded] == [True, False]
    assert len(requests) == 2, "asked once, not for every year"


def test_tables_of_an_older_version_get_the_new_columns(store: Store) -> None:
    table = store.table("kp_index")
    store.query(f"ALTER TABLE {table} DROP COLUMN definitive")
    store.settle()

    store.create_tables()
    store.settle()

    assert "definitive" in {r["column"] for r in store.query(f"SHOW COLUMNS FROM {table}")}


def test_gaps_in_the_stored_minutes(store: Store) -> None:
    rows = [plasma(m, 400.0) for m in range(6, 100) if not 20 <= m < 32]
    stored = {"published_at": NOW.isoformat()}
    store.write(("solar_wind_plasma", row | stored) for row in rows)
    store.settle()

    found = coverage(store, "solar_wind_plasma", NOW)

    assert [(gap.start, gap.minutes) for gap in found.gaps] == [(NOW - timedelta(minutes=31), 12)]
    assert "gap" in "\n".join(past_week(store, NOW))
