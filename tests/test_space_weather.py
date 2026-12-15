"""SWPC products: reading, checking (DQ-12) and publishing only what is new (FR-SW1)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import nats.errors
import pytest

from spaceweather.poller import Poll, Poller
from spaceweather.status import headline, storm_level
from spaceweather.stream import Message
from spaceweather.swpc import ALERTS, KP, MAG, PLASMA, FormatError, parse

NOW = datetime(2026, 12, 15, 13, 36, tzinfo=UTC)


def wind(time_tag: str = "2026-12-15T13:34:00", **overrides: Any) -> dict[str, Any]:
    return {
        "time_tag": time_tag,
        "active": True,
        "source": "SOLAR1",
        "proton_speed": 404.1,
        "proton_temperature": 121_000,
        "proton_density": 1.35,
        "proton_vx_gse": -403.2,
        "alpha_speed": None,
        "overall_quality": 0,
    } | overrides


def mag(**overrides: Any) -> dict[str, Any]:
    return {
        "time_tag": "2026-12-15T13:34:01",
        "active": False,
        "source": "IMAP",
        "bt": 3.95,
        "bx_gsm": 1.2,
        "by_gsm": -2.0,
        "bz_gsm": -3.26,
        "overall_quality": 0,
    } | overrides


KP_ROW = {"time_tag": "2026-12-15T06:00:00", "Kp": 3.33, "a_running": 18, "station_count": 8}
ALERT = {
    "product_id": "K04W",
    "issue_datetime": "2026-12-15 05:16:59.363",
    "message": "Space Weather Message Code: WARK04\r\nSerial Number: 1\r\n\r\n"
    "WARNING: Geomagnetic K-index of 4 expected\r\n",
}


def body(*records: dict[str, Any]) -> bytes:
    return json.dumps(records).encode()


class TestParse:
    def test_rows_get_our_names_and_utc(self) -> None:
        assert parse(PLASMA, body(wind()), NOW).rows == [
            {
                "ts": "2026-12-15T13:34:00+00:00",
                "source": "SOLAR1",
                "speed": 404.1,
                "density": 1.35,
                "temperature": 121_000.0,
                "active": True,
                "quality": 0,
            }
        ]
        [row] = parse(MAG, body(mag()), NOW).rows
        assert (row["ts"], row["source"]) == ("2026-12-15T13:34:01+00:00", "IMAP")
        assert (row["bt"], row["bz_gsm"], row["active"]) == (3.95, -3.26, False)
        [row] = parse(KP, body(KP_ROW), NOW).rows
        assert (row["source"], row["kp"], row["stations"]) == ("SWPC", 3.33, 8)
        [row] = parse(ALERTS, body(ALERT), NOW).rows
        assert (row["ts"], row["source"]) == ("2026-12-15T05:16:59.363000+00:00", "K04W")
        assert row["message"].splitlines()[-1] == "WARNING: Geomagnetic K-index of 4 expected"

    def test_files_are_newest_first_rows_oldest_first(self) -> None:
        parsed = parse(PLASMA, body(wind("2026-12-15T13:34:00"), wind("2026-12-15T13:33:00")), NOW)

        assert [row["ts"][14:16] for row in parsed.rows] == ["33", "34"]

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"proton_speed": 199}, "speed 199 is outside 200 to 2000"),
            ({"proton_speed": 2001.0}, "speed 2001 is outside 200 to 2000"),
            ({"proton_density": -9999.9}, "density -9999.9 is outside 0 to 10000"),
            ({"proton_speed": "404"}, "speed '404' is not a number"),
            ({"time_tag": "2026-12-15T13:42:00"}, "time 2026-12-15T13:42:00 is in the future"),
            ({"time_tag": "yesterday"}, "time 'yesterday' cannot be read"),
            ({"time_tag": None}, "time None cannot be read"),
        ],
    )
    def test_impossible_row_is_rejected_alone(self, overrides: dict[str, Any], reason: str) -> None:
        bad = wind(**overrides)

        parsed = parse(PLASMA, body(bad, wind()), NOW)

        assert len(parsed.rows) == 1
        assert [(r.reason, r.record) for r in parsed.rejected] == [(reason, bad)]

    def test_kp_range(self) -> None:
        ranges = [parse(KP, body(KP_ROW | {"Kp": kp}), NOW) for kp in (0, 9, 9.33, -1)]

        assert [len(parsed.rows) for parsed in ranges] == [1, 1, 0, 0]

    def test_missing_measurements(self) -> None:
        nothing = wind(proton_speed=None, proton_density=None, proton_temperature=None)

        parsed = parse(PLASMA, body(nothing, wind(proton_density=None)), NOW)

        assert (parsed.empty, parsed.rejected) == (1, [])
        assert [row["density"] for row in parsed.rows] == [None]

    @pytest.mark.parametrize(
        ("content", "problem"),
        [
            (b"<html>", "not JSON"),
            (b'{"error": 1}', "expected a list, got dict"),
            (body({"time_tag": "x", "speed": 1}), "fields missing: active, overall_quality"),
            (b'[["time_tag", "Kp"]]', "fields missing"),
        ],
    )
    def test_changed_layout_stops_the_product(self, content: bytes, problem: str) -> None:
        with pytest.raises(FormatError, match=problem):
            parse(PLASMA, content, NOW)


class Swpc:
    """A stand-in for services.swpc.noaa.gov and for NATS."""

    def __init__(self) -> None:
        self.content = body(wind("2026-12-15T13:33:00"), wind("2026-12-15T13:34:00"))
        self.version = 1
        self.status = 200
        self.requests: list[httpx.Request] = []
        self.sent: list[Message] = []
        self.nats_down = False
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        self.poller = Poller(http, self.publish, now=lambda: NOW)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status == 0:
            raise httpx.ConnectTimeout("slow")
        etag = f'"{self.version}"'
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        modified = f"Tue, 15 Dec 2026 13:35:{self.version:02d} GMT"
        headers = {"ETag": etag, "Last-Modified": modified}
        return httpx.Response(self.status, content=self.content, headers=headers)

    async def publish(self, messages: Sequence[Message]) -> int:
        if self.nats_down:
            raise nats.errors.ConnectionClosedError
        self.sent.extend(messages)
        return len(messages)

    def update(self, *records: dict[str, Any]) -> None:
        self.content, self.version = body(*records), self.version + 1

    def poll(self) -> Poll:
        self.sent.clear()
        return asyncio.run(self.poller.poll(PLASMA))

    def minutes(self) -> list[str]:
        return [json.loads(message.body)["row"]["ts"][14:16] for message in self.sent]


class TestPoller:
    def test_only_new_and_corrected_rows_are_published(self) -> None:
        swpc = Swpc()
        assert swpc.poll() == Poll("new", 2)
        assert swpc.sent[0].subject == "sw.solar_wind.plasma"
        assert json.loads(swpc.sent[0].body)["published_at"] == "2026-12-15T13:35:01+00:00"

        assert swpc.poll() == Poll("unchanged")
        assert swpc.sent == []

        swpc.update(
            wind("2026-12-15T13:33:00", proton_speed=500),
            wind("2026-12-15T13:34:00"),
            wind("2026-12-15T13:35:00"),
        )
        assert swpc.poll() == Poll("new", 2)
        assert swpc.minutes() == ["33", "35"]

    def test_value_that_changes_back_is_a_new_message(self) -> None:
        swpc = Swpc()
        ids = []
        for active in (True, False, True):
            swpc.update(wind(active=active))
            assert swpc.poll().new == 1
            ids.append(swpc.sent[0].id)

        assert len(set(ids)) == 3

    @pytest.mark.parametrize(("status", "reason"), [(503, "HTTP 503"), (0, "no response")])
    def test_error_skips_the_minute(self, status: int, reason: str) -> None:
        swpc = Swpc()
        swpc.status = status
        assert swpc.poll().status.startswith(reason)
        assert len(swpc.requests) == 1, "no retry within the minute"

        swpc.status = 200
        assert swpc.poll() == Poll("new", 2)

    def test_changed_layout_skips_the_product_and_recovers(self) -> None:
        swpc = Swpc()
        good, swpc.content = swpc.content, b"[{}]"
        assert "fields missing" in swpc.poll().status

        swpc.content = good
        assert swpc.poll() == Poll("new", 2)

    def test_rows_are_sent_again_if_nats_did_not_take_them(self) -> None:
        swpc = Swpc()
        swpc.nats_down = True
        assert swpc.poll().status.startswith("NATS not available")

        swpc.nats_down = False
        assert swpc.poll() == Poll("new", 2)
        assert "If-None-Match" not in swpc.requests[-1].headers

    def test_rejected_row_is_reported_once(self) -> None:
        swpc = Swpc()
        swpc.update(wind(proton_speed=5), wind("2026-12-15T13:33:00"))
        assert swpc.poll() == Poll("new", 1, rejected=1)
        [rejected] = [m for m in swpc.sent if m.subject == "dlq.sw.solar_wind.plasma"]
        assert json.loads(rejected.body)["reason"] == "speed 5 is outside 200 to 2000"

        swpc.update(wind(proton_speed=5), wind("2026-12-15T13:33:00"))
        assert swpc.poll() == Poll("unchanged")


def test_storm_level_follows_the_noaa_scale() -> None:
    levels = {4.33: "no storm", 4.67: "G1 storm", 5.33: "G1 storm", 5.67: "G2 storm"}
    levels |= {7.67: "G4 storm", 8.67: "G4 storm", 9.0: "G5 storm"}

    assert {kp: storm_level(kp) for kp in levels} == levels


def test_alert_headline() -> None:
    assert headline(ALERT["message"]) == "WARNING: Geomagnetic K-index of 4 expected"
    assert headline("Something new\nmore") == "Something new"
