"""Ingest run ids / branch names: `ingest-{source}-{YYYYMMDDTHHMMSSZ}`."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ingest.run import parse_run_id, run_id_for

T = datetime(2026, 11, 29, 12, 1, 8, tzinfo=UTC)


def test_run_id_for() -> None:
    assert run_id_for("spacetrack", T) == "ingest-spacetrack-20261129T120108Z"


@pytest.mark.parametrize("source", ["spacetrack", "celestrak"])
def test_round_trip(source: str) -> None:
    assert parse_run_id(run_id_for(source, T)) == (source, T)


@pytest.mark.parametrize(
    "name",
    [
        "main",
        "ingest-celestrak-latest",
        "ingest-20261129T120108Z",
        "screen-20261129T120108Z",
        "ingest-spacetrack-20261129T120108Z-retry",
    ],
)
def test_other_names_are_not_runs(name: str) -> None:
    assert parse_run_id(name) is None
