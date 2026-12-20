"""The alerts of PRD 7.4: each check, the log of openings and clearings, and failed checks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from alerts.check import (
    HISTORY,
    Alert,
    AlertLog,
    Blockable,
    Sources,
    catalog_not_screened,
    catalog_stale,
    check,
    load,
    merge_blocked,
    save,
    screening_slow,
    show,
    source_refusals,
    space_weather_gap,
    storm,
    update,
)
from ingest.sources import GroupState, SourceState
from screening.marker import ScreeningMarker
from screening.marker import read as read_marker
from screening.marker import write as write_marker

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def names(alerts: list[Alert]) -> list[str]:
    return [a.key for a in alerts]


def test_catalog_stale_after_six_hours() -> None:
    assert catalog_stale(NOW - timedelta(hours=5, minutes=59), NOW) == []
    [stale] = catalog_stale(NOW - timedelta(hours=7), NOW)
    assert stale.key == "Catalog stale: main"
    assert stale.detail == "last catalog merged 7.0 h ago (2026-12-20 05:00 UTC)"
    assert names(catalog_stale(None, NOW)) == ["Catalog stale: main"]


def test_one_alert_per_blocked_branch() -> None:
    assert merge_blocked([]) == []
    assert names(merge_blocked(["ingest-spacetrack-a", "ingest-satcat-b"])) == [
        "Merge blocked: ingest-spacetrack-a",
        "Merge blocked: ingest-satcat-b",
    ]


def test_screening_slow_when_it_took_or_has_run_more_than_30_minutes() -> None:
    started = ScreeningMarker(catalog="20261220T080000Z", started_at=NOW - timedelta(minutes=45))

    assert screening_slow(None, NOW) == []
    assert (
        screening_slow(started.model_copy(update={"started_at": NOW - timedelta(minutes=10)}), NOW)
        == []
    )
    [running] = screening_slow(started, NOW)
    assert running.key == "Screening slow: 20261220T080000Z"
    assert "has not ended: still running, or stopped without finishing" in running.detail

    took_40 = started.model_copy(
        update={"finished_at": NOW - timedelta(minutes=5), "outcome": "published"}
    )
    assert [a.detail for a in screening_slow(took_40, NOW)] == ["took 40 min (published)"]
    took_2 = started.model_copy(
        update={"finished_at": NOW - timedelta(minutes=43), "outcome": "published"}
    )
    assert screening_slow(took_2, NOW) == []


def test_each_blocked_source_names_its_unblock_command() -> None:
    blocked = GroupState(blocked_reason="HTTP 403 at 2026-12-20T10:00:00Z")
    sources = [
        Blockable(
            "CelesTrak",
            SourceState(groups={"satcat": blocked, "active": GroupState()}),
            "python -m ingest.celestrak unblock {group}",
        ),
        Blockable(
            "Space-Track",
            SourceState(groups={"spacetrack-gp": blocked}),
            "python -m ingest.spacetrack unblock",
        ),
        Blockable("Space-Track", SourceState(), "python -m ingest.history unblock"),
    ]

    alerts = source_refusals(sources)

    assert names(alerts) == [
        "Source refusal: CelesTrak satcat",
        "Source refusal: Space-Track spacetrack-gp",
    ]
    command = "`python -m ingest.celestrak unblock satcat`"
    assert alerts[0].detail == f"HTTP 403 at 2026-12-20T10:00:00Z; review, then run {command}"
    assert alerts[1].detail.endswith("`python -m ingest.spacetrack unblock`")


def test_space_weather_gap_after_ten_minutes() -> None:
    assert space_weather_gap(NOW - timedelta(minutes=9), NOW) == []
    assert names(space_weather_gap(NOW - timedelta(minutes=11), NOW)) == [
        "Space weather gap: solar wind"
    ]
    assert names(space_weather_gap(None, NOW)) == ["Space weather gap: solar wind"]


def test_storm_from_kp_five() -> None:
    assert storm(None) == []
    assert storm((NOW, 4.67)) == []
    [alert] = storm((NOW, 5.0))
    assert alert.detail == "Kp 5.00 for the 3 hours from 2026-12-20 12:00 UTC"


def test_alerts_open_once_and_clear_when_they_no_longer_hold() -> None:
    gap = Alert("Space weather gap", "solar wind", "newest row 11 min ago")
    later_gap = Alert("Space weather gap", "solar wind", "newest row 16 min ago")
    kp = Alert("Storm", "Kp", "Kp 5.33")

    log, opened = update(AlertLog(), [gap], NOW)
    assert [(e.change, e.name) for e in opened] == [("opened", "Space weather gap")]

    log, events = update(log, [later_gap, kp], NOW + timedelta(minutes=5))
    assert [(e.change, e.name) for e in events] == [("opened", "Storm")]
    assert log.open[gap.key].since == NOW, "an alert that still holds keeps when it opened"
    assert log.open[gap.key].detail == "newest row 16 min ago"

    log, events = update(log, [kp], NOW + timedelta(minutes=10))
    assert [(e.change, e.name) for e in events] == [("cleared", "Space weather gap")]
    assert list(log.open) == [kp.key]
    assert len(log.events) == 3


def test_the_log_keeps_only_recent_history() -> None:
    log = AlertLog()
    for k in range(HISTORY + 10):  # one event each: opened, cleared, opened, ...
        log, _ = update(
            log, [Alert("Storm", "Kp", "x")] if k % 2 == 0 else [], NOW + timedelta(minutes=k)
        )
    assert len(log.events) == HISTORY


def test_a_source_that_cannot_be_read_is_an_alert_and_the_others_still_run() -> None:
    def down() -> list[str]:
        raise ConnectionError("lakefs:8000 refused")

    sources = Sources(
        last_merge=lambda: NOW - timedelta(hours=1),
        blocked=down,
        marker=lambda: None,
        unscreened=lambda: None,
        sources=lambda: [],
        space_weather=lambda: (NOW - timedelta(minutes=30), (NOW, 6.0)),
    )

    alerts = check(sources, NOW)

    assert names(alerts) == [
        "Check failed: lakeFS: ingest branches",
        "Space weather gap: solar wind",
        "Storm: Kp",
    ]
    assert alerts[0].detail == "ConnectionError: lakefs:8000 refused"


def test_log_survives_a_save_and_shows_what_is_open(tmp_path: Path) -> None:
    log, _ = update(AlertLog(), [Alert("Storm", "Kp", "Kp 5.33")], NOW)
    save(log, tmp_path / "alerts.json")

    loaded = load(tmp_path / "alerts.json")

    assert loaded == log
    assert load(tmp_path / "missing.json") == AlertLog()
    assert show(loaded, NOW + timedelta(hours=1)) == [
        "last checked 2026-12-20 12:00 UTC",
        "open: 1",
        "  Storm: Kp - Kp 5.33 (since 2026-12-20 12:00 UTC)",
        "changes in the last 24 h: 1",
        "  2026-12-20 12:00 opened  Storm: Kp",
    ]


def test_screening_marker_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "state" / "screening.json"
    started = ScreeningMarker(catalog="20261220T080000Z", started_at=NOW)

    assert read_marker(path) is None
    write_marker(started, path)
    assert read_marker(path) == started
    finished = started.model_copy(
        update={"finished_at": NOW + timedelta(minutes=2), "outcome": "published"}
    )
    write_marker(finished, path)
    assert read_marker(path) == finished
    assert finished.seconds == 120.0


def test_a_catalog_not_screened_45_minutes_after_its_merge() -> None:
    assert catalog_not_screened(None, NOW) == []
    assert catalog_not_screened((NOW - timedelta(minutes=44), "20261220T112000Z"), NOW) == []
    [alert] = catalog_not_screened((NOW - timedelta(hours=13), "20261220T000000Z"), NOW)
    assert (alert.name, alert.subject) == ("Catalog not screened", "catalog 20261220T000000Z")
    assert alert.detail.startswith("merged ") and alert.detail.endswith("see docs/runbook.md")
