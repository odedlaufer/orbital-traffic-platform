"""The platform's alerts (PRD 7.4), kept on the laptop (ADR-0017).

`python -m alerts.check` runs the six checks of the PRD and one for a merged catalog that was not
screened, every 5 minutes from Kestra. An alert
opens when its condition first holds and clears when it no longer does; open alerts and the
history of openings and clearings are kept in `data/state/alerts.json`. `--show` prints them
(`make alerts`), and the API serves them at `/alerts`.

A data source that cannot be read is an alert too ("check failed"), so that a lake that is down
does not look like a quiet one.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import lakefs
from pydantic import BaseModel, Field

from ingest.bronze import latest_bronze_path
from ingest.celestrak import DEFAULT_STATE_PATH as CELESTRAK_STATE
from ingest.lake import LakeSettings, ensure_repository, make_client
from ingest.sources import SourceState
from ingest.spacetrack import DEFAULT_STATE_PATH as SPACETRACK_STATE
from ingest.spacetrack import GP_SUBJECT
from ingest.spacetrack import HISTORY_STATE_PATH as HISTORY_STATE
from screening.marker import DEFAULT_PATH as SCREENING_STATE
from screening.marker import ScreeningMarker
from screening.marker import read as read_marker
from screening.tables import table_path
from spaceweather.store import Store

LOG_PATH = Path("data/state/alerts.json")
STALE_AFTER = timedelta(hours=6)
SLOW_AFTER = timedelta(minutes=30)
UNSCREENED_AFTER = timedelta(minutes=45)  # a screening takes about 4 minutes
GAP_AFTER = timedelta(minutes=10)
STORM_KP = 5.0
HISTORY = 500  # events kept in the log
CATALOG_BRANCH_PREFIX = "ingest-spacetrack-"


@dataclass(frozen=True)
class Alert:
    name: str  # one of the PRD's alerts, or "Check failed"
    subject: str  # what it is about, so that one alert can hold for several things
    detail: str

    @property
    def key(self) -> str:
        return f"{self.name}: {self.subject}"


# ------------------------------------------------------------------------------- the checks


def catalog_stale(last_merge: datetime | None, now: datetime) -> list[Alert]:
    """No merge of a Space-Track catalog into main for 6 hours."""
    if last_merge is None:
        return [Alert("Catalog stale", "main", "no merged Space-Track catalog found on main")]
    if now - last_merge > STALE_AFTER:
        return [Alert("Catalog stale", "main", f"last catalog merged {_ago(last_merge, now)}")]
    return []


def merge_blocked(blocked_branches: Sequence[str]) -> list[Alert]:
    """Ingest branches whose checks blocked the merge and that are still kept."""
    return [
        Alert("Merge blocked", branch, "a blocking check failed; see its report")
        for branch in blocked_branches
    ]


def screening_slow(marker: ScreeningMarker | None, now: datetime) -> list[Alert]:
    """The last screening took more than 30 minutes, or started that long ago and has not ended."""
    if marker is None:
        return []
    if marker.finished_at is None:
        if now - marker.started_at > SLOW_AFTER:
            return [
                Alert(
                    "Screening slow",
                    marker.catalog,
                    f"started {_ago(marker.started_at, now)} and has not ended: still running, "
                    "or stopped without finishing",
                )
            ]
        return []
    seconds = marker.seconds or 0.0
    if seconds > SLOW_AFTER.total_seconds():
        return [
            Alert(
                "Screening slow", marker.catalog, f"took {seconds / 60:.0f} min ({marker.outcome})"
            )
        ]
    return []


def catalog_not_screened(unscreened: tuple[datetime, str] | None, now: datetime) -> list[Alert]:
    """The newest catalog was merged a while ago and has no screening: none ran or none finished."""
    if unscreened is None:
        return []
    merged, snapshot = unscreened
    if now - merged <= UNSCREENED_AFTER:
        return []
    detail = f"merged {_ago(merged, now)} and not screened; see docs/runbook.md"
    return [Alert("Catalog not screened", f"catalog {snapshot}", detail)]


@dataclass(frozen=True)
class Blockable:
    """A source whose state file holds blocks, and the command that clears one."""

    name: str
    state: SourceState
    unblock: str  # "{group}" is replaced by the blocked group


def source_refusals(sources: Sequence[Blockable]) -> list[Alert]:
    """Sources blocked after a refusal (any 403 from CelesTrak, 429 from Space-Track, and more)."""
    alerts = []
    for source in sources:
        for group, group_state in sorted(source.state.groups.items()):
            if group_state.blocked_reason:
                command = source.unblock.format(group=group)
                alerts.append(
                    Alert(
                        "Source refusal",
                        f"{source.name} {group}",
                        f"{group_state.blocked_reason}; review, then run `{command}`",
                    )
                )
    return alerts


def space_weather_gap(newest_row: datetime | None, now: datetime) -> list[Alert]:
    """No new solar wind row for 10 minutes."""
    if newest_row is None:
        return [Alert("Space weather gap", "solar wind", "no solar wind rows in QuestDB")]
    if now - newest_row > GAP_AFTER:
        return [Alert("Space weather gap", "solar wind", f"newest row {_ago(newest_row, now)}")]
    return []


def storm(latest_kp: tuple[datetime, float] | None) -> list[Alert]:
    """Kp 5 or more (informational)."""
    if latest_kp is None or latest_kp[1] < STORM_KP:
        return []
    ts, kp = latest_kp
    return [Alert("Storm", "Kp", f"Kp {kp:.2f} for the 3 hours from {ts:%Y-%m-%d %H:%M} UTC")]


def _ago(then: datetime, now: datetime) -> str:
    minutes = (now - then).total_seconds() / 60
    when = f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60:.1f} h"  # noqa: PLR2004
    return f"{when} ago ({then:%Y-%m-%d %H:%M} UTC)"


# ------------------------------------------------------------------------------ the log


class Opened(BaseModel):
    name: str
    subject: str
    detail: str
    since: datetime


class Event(BaseModel):
    at: datetime
    name: str
    subject: str
    change: str  # opened or cleared
    detail: str


class AlertLog(BaseModel):
    checked_at: datetime | None = None
    open: dict[str, Opened] = Field(default_factory=dict)
    events: list[Event] = Field(default_factory=list)


def update(
    log: AlertLog, now_holding: Sequence[Alert], now: datetime
) -> tuple[AlertLog, list[Event]]:
    """Open what newly holds, clear what no longer does; details of open alerts are refreshed."""
    holding = {alert.key: alert for alert in now_holding}
    events = [
        Event(at=now, name=a.name, subject=a.subject, change="opened", detail=a.detail)
        for key, a in holding.items()
        if key not in log.open
    ]
    events += [
        Event(at=now, name=o.name, subject=o.subject, change="cleared", detail=o.detail)
        for key, o in log.open.items()
        if key not in holding
    ]
    still_open = {
        key: Opened(
            name=a.name,
            subject=a.subject,
            detail=a.detail,
            since=log.open[key].since if key in log.open else now,
        )
        for key, a in holding.items()
    }
    history = (log.events + events)[-HISTORY:]
    return AlertLog(checked_at=now, open=still_open, events=history), events


def load(path: Path = LOG_PATH) -> AlertLog:
    if not path.exists():
        return AlertLog()
    return AlertLog.model_validate_json(path.read_text())


def save(log: AlertLog, path: Path = LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".alerts-", suffix=".json")
    with os.fdopen(fd, "w") as file:
        file.write(log.model_dump_json(indent=2))
    Path(tmp).replace(path)


# ------------------------------------------------------------------------- the data sources


def _repository() -> lakefs.Repository:
    lake = LakeSettings()
    return ensure_repository(make_client(lake), lake)


def last_catalog_merge(
    repo: lakefs.Repository | None = None, max_commits: int = 1000
) -> datetime | None:
    """When the newest Space-Track catalog was merged into main."""
    repo = repo or _repository()
    for commit in repo.branch("main").log(max_amount=max_commits):
        metadata = commit.metadata or {}
        if metadata.get("run_id", "").startswith(CATALOG_BRANCH_PREFIX) and "report" in metadata:
            return datetime.fromtimestamp(commit.creation_date, UTC)
    return None


def unscreened_catalog(repo: lakefs.Repository | None = None) -> tuple[datetime, str] | None:
    """When the newest catalog was merged and its snapshot, if main has no screening of it."""
    repo = repo or _repository()
    merged = last_catalog_merge(repo)
    ref = repo.ref("main")
    path = latest_bronze_path(ref, GP_SUBJECT)
    if merged is None or path is None:
        return None
    snapshot = PurePosixPath(path).name.split(".")[0]  # as screening.run names it
    if ref.object(table_path("screening_runs", snapshot)).exists():
        return None
    return merged, snapshot


def blocked_branches(repo: lakefs.Repository | None = None) -> list[str]:
    """Ingest branches with changes not on main whose last audit did not pass."""
    repo = repo or _repository()
    main = repo.branch("main")
    blocked = []
    for branch in repo.branches():
        if not branch.id.startswith("ingest-"):
            continue
        head = branch.head.get_commit()
        if (head.metadata or {}).get("passed") != "false":
            continue
        if next(iter(main.diff(branch, max_amount=1)), None) is not None:
            blocked.append(branch.id)
    return sorted(blocked)


def space_weather_now(
    store: Store | None = None,
) -> tuple[datetime | None, tuple[datetime, float] | None]:
    """The newest solar wind row, and the newest Kp."""
    store = store or Store()
    wind = store.query(
        f"SELECT ts FROM {store.table('solar_wind_plasma')} ORDER BY ts DESC LIMIT 1"
    )
    kp = store.query(f"SELECT ts, kp FROM {store.table('kp_index')} ORDER BY ts DESC LIMIT 1")
    newest = _timestamp(wind[0]["ts"]) if wind else None
    return newest, ((_timestamp(kp[0]["ts"]), float(kp[0]["kp"])) if kp else None)


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def source_states() -> list[Blockable]:
    def state(path: Path) -> SourceState:
        return SourceState.model_validate_json(path.read_text()) if path.exists() else SourceState()

    return [
        Blockable(
            "CelesTrak", state(CELESTRAK_STATE), "python -m ingest.celestrak unblock {group}"
        ),
        Blockable("Space-Track", state(SPACETRACK_STATE), "python -m ingest.spacetrack unblock"),
        Blockable("Space-Track", state(HISTORY_STATE), "python -m ingest.history unblock"),
    ]


# ------------------------------------------------------------------------------- one run


@dataclass(frozen=True)
class Sources:
    """Where each check gets its data; replaced in tests."""

    last_merge: Callable[[], datetime | None] = last_catalog_merge
    blocked: Callable[[], list[str]] = blocked_branches
    marker: Callable[[], ScreeningMarker | None] = lambda: read_marker(SCREENING_STATE)
    unscreened: Callable[[], tuple[datetime, str] | None] = unscreened_catalog
    sources: Callable[[], list[Blockable]] = source_states
    space_weather: Callable[[], tuple[datetime | None, tuple[datetime, float] | None]] = (
        space_weather_now
    )


def check(sources: Sources, now: datetime) -> list[Alert]:
    """Every alert that holds now; a source that cannot be read gives a "Check failed" alert."""
    alerts: list[Alert] = []

    def guarded(subject: str, run: Callable[[], list[Alert]]) -> None:
        try:
            alerts.extend(run())
        except Exception as exc:  # any failure to read is reported, not raised
            alerts.append(Alert("Check failed", subject, f"{type(exc).__name__}: {exc}"[:300]))

    guarded("lakeFS: catalog merges", lambda: catalog_stale(sources.last_merge(), now))
    guarded("lakeFS: ingest branches", lambda: merge_blocked(sources.blocked()))
    guarded("screening state", lambda: screening_slow(sources.marker(), now))
    guarded("lakeFS: screenings", lambda: catalog_not_screened(sources.unscreened(), now))
    guarded("source state", lambda: source_refusals(sources.sources()))

    def weather() -> list[Alert]:
        newest, kp = sources.space_weather()
        return space_weather_gap(newest, now) + storm(kp)

    guarded("QuestDB: space weather", weather)
    return alerts


def show(log: AlertLog, now: datetime, hours: float = 24) -> list[str]:
    checked = f"{log.checked_at:%Y-%m-%d %H:%M} UTC" if log.checked_at else "never"
    lines = [f"last checked {checked}", f"open: {len(log.open)}"]
    lines += [
        f"  {o.name}: {o.subject} - {o.detail} (since {o.since:%Y-%m-%d %H:%M} UTC)"
        for o in log.open.values()
    ]
    recent = [e for e in log.events if now - e.at <= timedelta(hours=hours)]
    lines.append(f"changes in the last {hours:.0f} h: {len(recent)}")
    lines += [f"  {e.at:%Y-%m-%d %H:%M} {e.change:7s} {e.name}: {e.subject}" for e in recent[-20:]]
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m alerts.check", description=__doc__)
    parser.add_argument("--show", action="store_true", help="print open alerts and recent changes")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    if args.show:
        print("\n".join(show(load(), now)))
        return 0
    log, events = update(load(), check(Sources(), now), now)
    save(log)
    for event in events:
        print(f"{event.change} {event.name}: {event.subject} - {event.detail}")
    print(f"{len(log.open)} open alerts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
