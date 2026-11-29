"""Unit tests for bronze naming, hashing and provenance metadata."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ingest.bronze import bronze_metadata, bronze_path, sha256_hex, snapshot_id
from ingest.celestrak import USER_AGENT, Fetched

T0 = datetime(2026, 11, 29, 9, 27, 58, 123456, tzinfo=UTC)


def fetched(**overrides: object) -> Fetched:
    values: dict[str, object] = {
        "group": "stations",
        "url": "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=json",
        "body": b"[]",
        "fetched_at": T0,
        "etag": None,
        "last_modified": None,
    }
    values.update(overrides)
    return Fetched(**values)  # type: ignore[arg-type]


def test_snapshot_id_is_sortable_utc() -> None:
    israel = timezone(timedelta(hours=2))

    assert snapshot_id(T0) == "20261129T092758Z"
    assert snapshot_id(datetime(2026, 11, 29, 11, 27, 58, tzinfo=israel)) == "20261129T092758Z"


def test_snapshot_id_refuses_naive_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        snapshot_id(datetime(2026, 11, 29))  # noqa: DTZ001


def test_bronze_path() -> None:
    assert bronze_path("stations", T0) == "bronze/gp/stations/20261129T092758Z.json"


def test_sha256_hex() -> None:
    assert sha256_hex(b"orbit") == hashlib.sha256(b"orbit").hexdigest()


def test_metadata_without_validators() -> None:
    meta = bronze_metadata(fetched(), "ingest-celestrak-20261129T092758Z")

    assert meta == {
        "source": "celestrak",
        "source_url": "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=json",
        "fetched_at": "2026-11-29T09:27:58.123456+00:00",
        "http_status": "200",
        "sha256": hashlib.sha256(b"[]").hexdigest(),
        "user_agent": USER_AGENT,
        "run_id": "ingest-celestrak-20261129T092758Z",
    }


def test_metadata_includes_validators_when_present() -> None:
    meta = bronze_metadata(
        fetched(etag='"v1"', last_modified="Sun, 29 Nov 2026 09:00:00 GMT"), "run"
    )

    assert meta["etag"] == '"v1"'
    assert meta["last_modified"] == "Sun, 29 Nov 2026 09:00:00 GMT"
