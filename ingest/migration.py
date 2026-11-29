"""Migration report (FR-CAT6): the objects a TLE-based pipeline would miss.

A TLE line holds the catalog number in five columns, so a classic TLE pipeline stops at 99999.
The Alpha-5 scheme (a letter in the first column, I and O excluded) stretches the field to
339999, but only for parsers that know it. OMM carries the number as a plain integer, which is
why this platform ingests OMM only (ADR-006).

Each ingest run writes `_reports/migration/{run_id}.json` on its branch, so the report is merged
together with the data it describes. It lists every object with a catalog number of 100000 or
more, its Alpha-5 form where one exists, and the change since the previous report of the same
source and groups.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

import lakefs
import pyarrow as pa

from ingest.bronze import JSON, latest_object
from ingest.lake import get_object, put_object
from ingest.omm import SIX_DIGIT_THRESHOLD

MIGRATION_PREFIX = "_reports/migration"
ALPHA5_MAX = 339_999
ALPHA5_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"


def alpha5(norad_id: int) -> str | None:
    """The 5-character TLE form of a catalog number, or None if no TLE can hold it."""
    if norad_id < SIX_DIGIT_THRESHOLD:
        return f"{norad_id:05d}"
    if norad_id <= ALPHA5_MAX:
        return f"{ALPHA5_LETTERS[norad_id // 10_000 - 10]}{norad_id % 10_000:04d}"
    return None


@dataclass(frozen=True)
class Snapshot:
    """The ingest run a report describes."""

    run_id: str
    source: str
    groups: list[str]
    snapshot_ts: datetime


@dataclass(frozen=True)
class MissedObject:
    norad_id: int
    object_name: str | None
    intl_designator: str | None
    alpha5: str | None


@dataclass(frozen=True)
class MigrationReport:
    run_id: str
    source: str
    groups: list[str]
    snapshot_ts: str
    objects: int
    six_digit: int
    alpha5_only: int
    beyond_alpha5: int
    previous_run_id: str | None
    previous_six_digit: int | None
    new_six_digit: list[int] = field(default_factory=list)
    gone_six_digit: list[int] = field(default_factory=list)
    missed: list[MissedObject] = field(default_factory=list)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), indent=2).encode()


def migration_report_path(run_id: str) -> str:
    return f"{MIGRATION_PREFIX}/{run_id}.json"


def build_report(
    elements: pa.Table, snapshot: Snapshot, previous: dict[str, Any] | None
) -> MigrationReport:
    """Count and list the 6-digit objects in one snapshot's element rows."""
    names: dict[int, tuple[str | None, str | None]] = {}
    for row in elements.select(["norad_id", "object_name", "intl_designator"]).to_pylist():
        names.setdefault(int(row["norad_id"]), (row["object_name"], row["intl_designator"]))
    six = sorted(i for i in names if i >= SIX_DIGIT_THRESHOLD)
    missed = [MissedObject(i, *names[i], alpha5(i)) for i in six]

    previous_ids: set[int] | None = None
    if previous is not None:
        previous_ids = {int(m["norad_id"]) for m in previous["missed"]}
    return MigrationReport(
        run_id=snapshot.run_id,
        source=snapshot.source,
        groups=snapshot.groups,
        snapshot_ts=snapshot.snapshot_ts.isoformat(),
        objects=len(names),
        six_digit=len(six),
        alpha5_only=sum(1 for m in missed if m.alpha5 is not None),
        beyond_alpha5=sum(1 for m in missed if m.alpha5 is None),
        previous_run_id=None if previous is None else previous["run_id"],
        previous_six_digit=None if previous_ids is None else len(previous_ids),
        new_six_digit=[] if previous_ids is None else sorted(set(six) - previous_ids),
        gone_six_digit=[] if previous_ids is None else sorted(previous_ids - set(six)),
        missed=missed,
    )


def previous_report(ref: lakefs.Reference, source: str, groups: list[str]) -> dict[str, Any] | None:
    """Newest report at `ref` for the same source and groups, or None."""
    path = latest_object(ref, f"{MIGRATION_PREFIX}/ingest-{source}-", ".json")
    if path is None:
        return None
    report: dict[str, Any] = json.loads(get_object(ref, path))
    return report if report["groups"] == groups else None


def write_migration_report(
    branch: lakefs.Branch, main: lakefs.Reference, elements: pa.Table, snapshot: Snapshot
) -> tuple[str, MigrationReport]:
    """Build the report against the previous one on `main` and write it on `branch`."""
    report = build_report(
        elements, snapshot, previous_report(main, snapshot.source, snapshot.groups)
    )
    path = migration_report_path(snapshot.run_id)
    put_object(branch, path, report.to_json(), JSON)
    return path, report
