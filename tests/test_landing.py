"""Durable landing: atomic save, replay order, and nothing incomplete is ever replayed."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ingest.landing import Landing
from ingest.sources import Fetched

T0 = datetime(2026, 11, 30, 11, 23, 4, 144161, tzinfo=UTC)
T1 = datetime(2026, 11, 30, 13, 17, tzinfo=UTC)


def fetched(group: str = "satcat", at: datetime = T0, body: bytes = b"a,b\n1,2\n") -> Fetched:
    return Fetched(group, f"https://example.test/{group}", body, at, '"etag-1"', "Sun, 29 Nov")


def test_saved_download_is_replayed_exactly(tmp_path: Path) -> None:
    landing = Landing(tmp_path)
    original = fetched()

    landing.save("satcat", original)

    assert landing.pending("satcat") == [original]
    assert landing.pending("spacetrack") == []
    assert not list(tmp_path.rglob(".landing-*"))  # no temporary files left behind


def test_pending_is_oldest_first(tmp_path: Path) -> None:
    landing = Landing(tmp_path)
    late, early = fetched("b", T1), fetched("a", T0)
    landing.save("celestrak", late)
    landing.save("celestrak", early)

    assert landing.pending("celestrak") == [early, late]


def test_incomplete_or_corrupt_downloads_are_not_replayed(tmp_path: Path) -> None:
    landing = Landing(tmp_path)
    body_only = landing.save("celestrak", fetched("body-only"))
    body_only.with_suffix(".json").unlink()
    no_body = landing.save("celestrak", fetched("no-body"))
    no_body.unlink()
    corrupt = landing.save("celestrak", fetched("corrupt"))
    corrupt.write_bytes(b"truncated")

    assert landing.pending("celestrak") == []


def test_discard_removes_body_and_sidecar(tmp_path: Path) -> None:
    landing = Landing(tmp_path)
    original = fetched()
    landing.save("satcat", original)

    landing.discard("satcat", original)

    assert landing.pending("satcat") == []
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
