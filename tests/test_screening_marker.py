"""`screening.run` writes when it started and how it ended, also when the screening fails."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from screening import run
from screening.marker import read

TAKEN = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)


@pytest.fixture
def lake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No lakeFS: inputs come from here; the marker goes to tmp_path/data/state/."""
    monkeypatch.chdir(tmp_path)
    head = SimpleNamespace(get_commit=lambda: SimpleNamespace(id="c0ffee"))
    repo = SimpleNamespace(branch=lambda _: SimpleNamespace(head=head), ref=lambda _: None)
    monkeypatch.setattr(run, "LakeSettings", lambda: SimpleNamespace(default_branch="main"))
    monkeypatch.setattr(run, "make_client", lambda _: None)
    monkeypatch.setattr(run, "ensure_repository", lambda *_: repo)
    inputs = SimpleNamespace(gp_snapshot="20261220T080000Z", taken_at=TAKEN, satcat=None)
    monkeypatch.setattr(run, "read_inputs", lambda *_: inputs)
    monkeypatch.setattr(run, "select_objects", lambda _: None)


def test_a_failed_screening_still_writes_its_end(
    lake: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*_: Any) -> None:
        raise RuntimeError("worker lost")

    monkeypatch.setattr(run, "screen", fails)

    with pytest.raises(RuntimeError, match="worker lost"):
        run.main(["--workers", "1"])

    marker = read(Path("data/state/screening.json"))
    assert marker is not None
    assert (marker.catalog, marker.outcome) == ("20261220T080000Z", "failed")
    assert marker.finished_at is not None and marker.finished_at >= marker.started_at


def test_a_screening_that_is_not_published_says_so(
    lake: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "screen", lambda *_: SimpleNamespace(conjunctions=None))
    monkeypatch.setattr(run, "replace", lambda result, **_: result)
    monkeypatch.setattr(run, "label_pairs", lambda *_: None)
    monkeypatch.setattr(run, "print_screening", lambda *_: None)

    assert run.main(["--hours", "1"]) == 0

    marker = read(Path("data/state/screening.json"))
    assert marker is not None and marker.outcome == "not published"
