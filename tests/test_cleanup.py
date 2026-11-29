"""Ingest branch retention rules (FR-WAP3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from validate.cleanup import Action, branch_time, decide

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("source", ["celestrak", "spacetrack"])
def test_branch_time_parses_the_run_timestamp(source: str) -> None:
    assert branch_time(f"ingest-{source}-20261129T093814Z") == datetime(
        2026, 11, 29, 9, 38, 14, tzinfo=UTC
    )


@pytest.mark.parametrize("name", ["main", "ingest-celestrak-latest", "screen-20261129T093814Z"])
def test_other_names_have_no_time(name: str) -> None:
    assert branch_time(name) is None


def test_branch_without_changes_is_deleted_at_any_age() -> None:
    decision = decide("ingest-celestrak-20261210T110000Z", has_changes=False, now=NOW)

    assert decision.action is Action.DELETE
    assert "merged or empty" in decision.reason


@pytest.mark.parametrize(("age_days", "action"), [(6, Action.KEEP), (8, Action.DELETE)])
def test_unmerged_branch_is_kept_for_seven_days(age_days: int, action: Action) -> None:
    started = NOW - timedelta(days=age_days)
    name = f"ingest-celestrak-{started:%Y%m%dT%H%M%SZ}"

    assert decide(name, has_changes=True, now=NOW).action is action


def test_foreign_branch_is_never_touched() -> None:
    assert decide("main", has_changes=False, now=NOW).action is Action.KEEP
