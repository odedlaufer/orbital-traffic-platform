"""Ten years of Kp and solar wind (FR-SW4), and the minutes that are missing (FR-SW3)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ingest.sources import SourceRefusedError, TransientError
from spaceweather.gaps import Gap, find_gaps, measure
from spaceweather.history import (
    OMNI_COLUMNS,
    OMNI_WORDS,
    FileFormatError,
    download,
    parse_kp,
    parse_omni,
)

KP_FILE = """\
# PURPOSE: This file distributes the geomagnetic planetary three-hour index Kp
#YYY MM DD hh.h hh._m        days      days_m     Kp   ap D
2015 12 31 21.0 22.50 30680.87500 30680.93750  5.333   56 1
2024 05 11 00.0 01.50 33733.00000 33733.06250  9.000  400 1
2026 12 15 09.0 10.50 34681.37500 34681.43750  3.667   22 0
2026 12 15 12.0 13.50 34681.50000 34681.56250 -1.000   -1 0
"""


def omni_line(year: int, day: int, hour: int, **values: float) -> str:
    """A line as in omni2_YYYY.dat, with fill values for everything that is not given."""
    words = ["0"] * OMNI_WORDS
    words[:3] = [str(year), str(day), str(hour)]
    for column, (word, fill, _) in OMNI_COLUMNS.items():
        words[word - 1] = str(values.get(column, fill))
    return " ".join(words)


class TestKp:
    def test_rows_since_2016_without_missing_values(self) -> None:
        parsed = parse_kp(KP_FILE)

        assert (parsed.table, parsed.rejected) == ("kp_index", 0)
        assert parsed.rows == [
            {"ts": "2024-05-11T00:00:00+00:00", "source": "GFZ", "kp": 9.0, "definitive": True},
            {"ts": "2026-12-15T09:00:00+00:00", "source": "GFZ", "kp": 3.667, "definitive": False},
        ]

    def test_impossible_value_is_rejected(self) -> None:
        parsed = parse_kp(KP_FILE.replace(" 9.000", "19.000"))

        assert (len(parsed.rows), parsed.rejected) == (1, 1)

    @pytest.mark.parametrize("line", ["2024 05 11 00.0 9.000", "2024 13 11 0 0 0 0 5.0 1 1"])
    def test_other_layout_loads_nothing(self, line: str) -> None:
        with pytest.raises(FileFormatError):
            parse_kp(KP_FILE + line)


class TestOmni:
    def test_hours_with_fill_values(self) -> None:
        storm = omni_line(2024, 132, 1, speed=750, density=20.5, bt=48.1, bz_gsm=-40.2, dst=-400)
        future = omni_line(2024, 366, 23)

        parsed = parse_omni(f"{storm}\n{future}\n")

        assert parsed.table == "solar_wind_hourly"
        assert parsed.rows == [
            {
                "ts": "2024-05-11T01:00:00+00:00",
                "source": "OMNI",
                "bt": 48.1,
                "bz_gsm": -40.2,
                "temperature": None,
                "density": 20.5,
                "speed": 750.0,
                "dst": -400.0,
            }
        ]

    def test_impossible_hour_is_rejected(self) -> None:
        lines = [omni_line(2024, 1, 0, speed=9000.0), omni_line(2024, 1, 1, speed=400.0)]

        parsed = parse_omni("\n".join(lines))

        assert (len(parsed.rows), parsed.rejected) == (1, 1)

    def test_other_layout_loads_nothing(self) -> None:
        with pytest.raises(FileFormatError, match="54 words instead of 55"):
            parse_omni(omni_line(2024, 1, 0).rsplit(" ", 1)[0])


class TestDownload:
    URL = "https://example.test/files/kp.txt"

    def client(self, requests: list[httpx.Request], status: int = 200) -> httpx.Client:
        modified = "Mon, 14 Dec 2026 05:00:00 GMT"

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if status == 0:
                raise httpx.ConnectTimeout("slow")
            if request.headers.get("If-Modified-Since") == modified:
                return httpx.Response(304)
            return httpx.Response(status, text="data", headers={"Last-Modified": modified})

        return httpx.Client(transport=httpx.MockTransport(answer))

    def test_unchanged_file_is_not_downloaded_again(self, tmp_path: Path) -> None:
        requests: list[httpx.Request] = []
        http = self.client(requests)

        path, new = download(http, self.URL, tmp_path / "new")
        again, new_again = download(http, self.URL, tmp_path / "new")

        assert (path.read_text(), path.name, new) == ("data", "kp.txt", True)
        assert (again, new_again) == (path, False)
        assert "orbital-traffic-platform" in requests[0].headers["User-Agent"]

    @pytest.mark.parametrize(("status", "error"), [(403, SourceRefusedError), (0, TransientError)])
    def test_error_keeps_the_old_file(
        self, tmp_path: Path, status: int, error: type[Exception]
    ) -> None:
        (tmp_path / "kp.txt").write_text("old")

        with pytest.raises(error):
            download(self.client([], status), self.URL, tmp_path)

        assert (tmp_path / "kp.txt").read_text() == "old"


DAY = datetime(2026, 12, 14, tzinfo=UTC)


def minutes(start: int, end: int) -> list[datetime]:
    return [DAY + timedelta(minutes=number) for number in range(start, end)]


def test_gaps_are_runs_of_missing_minutes() -> None:
    present = [*minutes(20, 30), *minutes(5, 10), *minutes(5, 6), *minutes(31, 50)]

    gaps = find_gaps(present, DAY, DAY + timedelta(hours=1))

    assert [(gap.start.minute, gap.end.minute, gap.minutes) for gap in gaps] == [
        (0, 4, 5),
        (10, 19, 10),
        (30, 30, 1),
        (50, 59, 10),
    ]
    assert find_gaps(minutes(0, 60), DAY, DAY + timedelta(hours=1)) == []
    assert find_gaps([], DAY, DAY + timedelta(hours=1)) == [Gap(DAY, 60)]


def test_coverage_per_day() -> None:
    start, end = DAY + timedelta(hours=12), DAY + timedelta(hours=36)
    present = [*minutes(720, 1380), *minutes(1512, 2160)]  # 23:00 to 01:12 is missing

    found = measure(present, start, end)

    assert found.days == {
        date(2026, 12, 14): pytest.approx(11 / 12),
        date(2026, 12, 15): pytest.approx(0.9),
    }
    assert [gap.minutes for gap in found.gaps] == [132]
