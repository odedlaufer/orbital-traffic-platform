"""Run-level data quality checks on an ingest branch (PRD §7.1: DQ-01, DQ-02, DQ-08, DQ-09).

`validate_ingest_branch` compares an ingest branch with main and returns a `ValidationReport`.
It needs only the branch name: new bronze snapshots and touched silver partitions are found
with a lakeFS diff, so validation can run as its own task, independent of the ingest process.

| Check | Severity | Rule |
| --- | --- | --- |
| DQ-01 | block | payload is a non-empty OMM JSON array; record count within ±5% of the group's
                  previous snapshot on main |
| DQ-02 | block | Great Expectations suite on touched silver partitions: required fields not
                  null, (norad_id, epoch) unique, catalog number int64 and positive |
| DQ-08 | warn  | objects present in the previous snapshot but missing now are listed (SATCAT
                  will explain decays once it is ingested) |
| DQ-09 | block | the group's count of 6-digit catalog numbers does not drop by more than 5%; a
                  smaller drop only warns and lists the missing objects (new objects re-enter) |

The 5% rules assume groups that cover a stable slice of the catalog (e.g. `active`, debris
groups); rolling groups such as `last-30-days` naturally shed objects.

SATCAT branches get the same IDs applied to the satellite catalog: DQ-01 (readable CSV; the
catalog never shrinks, since decayed objects stay in it), DQ-02 (Great Expectations: `norad_id`
unique and not null, known object types) and DQ-09 (6-digit count never drops).

History branches (ADR-0007) get DQ-01 (each response is readable and holds only the objects and
epochs that were asked for), DQ-02 (same suite as the live table) and DQ-08 (objects without any
history are listed). Each branch is checked only for the subjects it changed.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

import lakefs
import pyarrow as pa

os.environ.setdefault("GX_ANALYTICS_ENABLED", "false")

import great_expectations as gx
from great_expectations.data_context.types.base import ProgressBarsConfig
from great_expectations.expectations.core.expect_column_distinct_values_to_be_in_set import (
    ExpectColumnDistinctValuesToBeInSet,
)
from great_expectations.expectations.core.expect_column_to_exist import ExpectColumnToExist
from great_expectations.expectations.core.expect_column_values_to_be_between import (
    ExpectColumnValuesToBeBetween,
)
from great_expectations.expectations.core.expect_column_values_to_be_of_type import (
    ExpectColumnValuesToBeOfType,
)
from great_expectations.expectations.core.expect_column_values_to_be_unique import (
    ExpectColumnValuesToBeUnique,
)
from great_expectations.expectations.core.expect_column_values_to_not_be_null import (
    ExpectColumnValuesToNotBeNull,
)
from great_expectations.expectations.core.expect_compound_columns_to_be_unique import (
    ExpectCompoundColumnsToBeUnique,
)
from great_expectations.expectations.expectation import Expectation

from ingest.bronze import (
    BRONZE_GP_PREFIX,
    BRONZE_SATCAT_PREFIX,
    group_of,
    latest_bronze_path,
    latest_object,
)
from ingest.history_lake import BRONZE_HISTORY_PREFIX, HISTORY_GROUP, SILVER_HISTORY_PREFIX
from ingest.lake import LakeSettings, ensure_repository, get_object, make_client
from ingest.omm import SCHEMA, SIX_DIGIT_THRESHOLD, load_omm_json
from ingest.run import parse_run_id
from ingest.satcat import OBJECT_TYPES, SATCAT_SCHEMA, SILVER_SATCAT_PATH, parse_satcat_csv
from ingest.silver import SILVER_GP_PREFIX, from_parquet

COUNT_TOLERANCE = 0.05
MAX_LISTED_IDS = 50
REQUIRED_SILVER_COLUMNS = (
    "norad_id",
    "epoch",
    "mean_motion",
    "eccentricity",
    "inclination",
    "raan",
    "arg_perigee",
    "mean_anomaly",
    "bstar",
    "element_set_no",
    "source",
    "snapshot_ts",
)
MAX_CATALOG_NUMBER = 999_999_999


class Severity(StrEnum):
    BLOCK = "block"
    WARN = "warn"


@dataclass(frozen=True)
class CheckResult:
    check: str
    severity: Severity
    passed: bool
    subject: str
    detail: str
    observed: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationReport:
    run_id: str
    base_ref: str
    checked_at: datetime
    results: list[CheckResult]

    @property
    def blocking_failures(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed and r.severity is Severity.BLOCK]

    @property
    def warnings(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed and r.severity is Severity.WARN]

    @property
    def passed(self) -> bool:
        return not self.blocking_failures

    def summary(self) -> str:
        return (
            f"{len(self.results)} checks, {len(self.blocking_failures)} blocking failures, "
            f"{len(self.warnings)} warnings"
        )

    def to_json(self) -> bytes:
        payload = asdict(self) | {"passed": self.passed, "summary": self.summary()}
        return json.dumps(payload, default=str, indent=2).encode()


# ---------------------------------------------------------------- pure checks


def check_payload(group: str, current: bytes, previous: bytes | None) -> list[CheckResult]:
    """DQ-01 for one group: readable payload and record count close to the previous snapshot."""
    try:
        records = load_omm_json(current)
    except ValueError as exc:
        return [_result("DQ-01", Severity.BLOCK, False, group, f"unreadable payload: {exc}")]
    if not records:
        return [_result("DQ-01", Severity.BLOCK, False, group, "payload is an empty array")]
    if previous is None:
        return [
            _result(
                "DQ-01",
                Severity.BLOCK,
                True,
                group,
                "no previous snapshot on main; count check skipped",
                records=len(records),
            )
        ]
    previous_count = len(load_omm_json(previous))
    change = (len(records) - previous_count) / previous_count if previous_count else 1.0
    return [
        _result(
            "DQ-01",
            Severity.BLOCK,
            abs(change) <= COUNT_TOLERANCE,
            group,
            f"{len(records)} records vs {previous_count} previously ({change:+.1%}, "
            f"limit ±{COUNT_TOLERANCE:.0%})",
            records=len(records),
            previous_records=previous_count,
            change=round(change, 4),
        )
    ]


def check_disappearances(group: str, current_ids: set[int], previous_ids: set[int]) -> CheckResult:
    """DQ-08: objects that were in the previous snapshot but are not in this one."""
    missing = sorted(previous_ids - current_ids)
    return _result(
        "DQ-08",
        Severity.WARN,
        not missing,
        group,
        f"{len(missing)} objects disappeared" + (f": {_listed(missing)}" if missing else ""),
        missing=len(missing),
    )


def check_six_digit(
    group: str, current_ids: set[int], previous_ids: set[int] | None, *, tolerance: float = 0.0
) -> CheckResult:
    """DQ-09: the 6-digit catalog-number count must not drop by more than `tolerance`.

    A pipeline that loses 6-digit support loses them all at once, so that blocks. A drop within
    the tolerance is a warning listing the missing objects: they re-entered, or their elements
    left the query's epoch window.
    """
    current = _six_digit(current_ids)
    if previous_ids is None:
        return _result(
            "DQ-09",
            Severity.BLOCK,
            True,
            group,
            f"{current} six-digit objects; no previous snapshot",
            six_digit=current,
        )
    previous = _six_digit(previous_ids)
    lost = previous - current
    missing = sorted(i for i in previous_ids - current_ids if i >= SIX_DIGIT_THRESHOLD)
    return _result(
        "DQ-09",
        Severity.WARN if 0 < lost <= previous * tolerance else Severity.BLOCK,
        lost <= 0,
        group,
        f"{current} six-digit objects vs {previous} previously"
        + (f"; missing: {_listed(missing)}" if lost > 0 else ""),
        six_digit=current,
        previous_six_digit=previous,
    )


def check_silver_expectations(table: pa.Table, subject: str = "silver") -> CheckResult:
    """DQ-02: Great Expectations suite over silver GP element rows."""
    expectations: list[Expectation] = []
    for column in REQUIRED_SILVER_COLUMNS:
        expectations += [
            ExpectColumnToExist(column=column),
            ExpectColumnValuesToNotBeNull(column=column),
        ]
    expectations += [
        ExpectCompoundColumnsToBeUnique(column_list=["norad_id", "epoch"]),
        ExpectColumnValuesToBeOfType(column="norad_id", type_="int64"),
        ExpectColumnValuesToBeBetween(column="norad_id", min_value=1, max_value=MAX_CATALOG_NUMBER),
    ]
    return _run_suite(subject, "gp_elements", table, expectations)


def check_satcat_expectations(table: pa.Table) -> CheckResult:
    """DQ-02 for the satellite catalog: one row per object, known object types."""
    expectations: list[Expectation] = [
        ExpectColumnValuesToNotBeNull(column="norad_id"),
        ExpectColumnValuesToBeUnique(column="norad_id"),
        ExpectColumnValuesToBeOfType(column="norad_id", type_="int64"),
        ExpectColumnValuesToNotBeNull(column="object_type"),
        ExpectColumnDistinctValuesToBeInSet(column="object_type", value_set=sorted(OBJECT_TYPES)),
    ]
    return _run_suite("satcat", "satcat", table, expectations)


def check_satcat_payload(current: bytes, previous: bytes | None) -> list[CheckResult]:
    """DQ-01 and DQ-09 for a SATCAT download: readable, never shrinking, 6-digit count kept."""
    try:
        current_ids = _satcat_ids(current)
    except ValueError as exc:
        return [_result("DQ-01", Severity.BLOCK, False, "satcat", f"unreadable CSV: {exc}")]
    if not current_ids:
        return [_result("DQ-01", Severity.BLOCK, False, "satcat", "no catalog rows")]
    if previous is None:
        return [
            _result(
                "DQ-01",
                Severity.BLOCK,
                True,
                "satcat",
                f"{len(current_ids)} objects; no previous catalog on main",
                rows=len(current_ids),
            ),
            check_six_digit("satcat", current_ids, None),
        ]
    previous_ids = _satcat_ids(previous)
    return [
        _result(
            "DQ-01",
            Severity.BLOCK,
            len(current_ids) >= len(previous_ids),
            "satcat",
            f"{len(current_ids)} objects vs {len(previous_ids)} previously "
            "(the catalog never shrinks)",
            rows=len(current_ids),
            previous_rows=len(previous_ids),
        ),
        check_six_digit("satcat", current_ids, previous_ids),
    ]


@dataclass(frozen=True)
class HistoryResponse:
    """One `gp_history` response and the query it answers."""

    name: str
    norad_ids: frozenset[int]
    start: date
    end: date


def check_history_payloads(
    responses: Iterable[tuple[HistoryResponse, bytes]],
) -> list[CheckResult]:
    """DQ-01 and DQ-08 for history: every response matches its query; objects without history."""
    asked: set[int] = set()
    seen: set[int] = set()
    problems: list[str] = []
    count = rows = 0
    for response, body in responses:
        count += 1
        asked |= response.norad_ids
        try:
            records = load_omm_json(body)
            found = {int(r["NORAD_CAT_ID"]) for r in records}
            days = {date.fromisoformat(str(r["EPOCH"])[:10]) for r in records}
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{response.name}: unreadable ({exc})")
            continue
        rows += len(records)
        seen |= found
        if found - response.norad_ids:
            problems.append(f"{response.name}: objects that were not asked for")
        if any(day < response.start or day > response.end for day in days):
            problems.append(f"{response.name}: epochs outside {response.start}..{response.end}")
    without = sorted(asked - seen)
    return [
        _result(
            "DQ-01",
            Severity.BLOCK,
            not problems and rows > 0,
            HISTORY_GROUP,
            f"{count} responses with {rows} element sets"
            + (f"; {'; '.join(problems)}" if problems else ""),
            responses=count,
            rows=rows,
        ),
        _result(
            "DQ-08",
            Severity.WARN,
            not without,
            HISTORY_GROUP,
            f"{len(without)} of {len(asked)} objects have no history"
            + (f": {_listed(without)}" if without else ""),
            missing=len(without),
        ),
    ]


def _run_suite(
    subject: str, name: str, table: pa.Table, expectations: list[Expectation]
) -> CheckResult:
    if table.num_rows == 0:
        return _result("DQ-02", Severity.BLOCK, True, subject, f"no {name} rows to check")

    logging.getLogger("great_expectations").setLevel(logging.ERROR)
    context = gx.get_context(mode="ephemeral")
    context.variables.progress_bars = ProgressBarsConfig(globally=False)
    batch_definition = (
        context.data_sources.add_pandas(subject)
        .add_dataframe_asset(name)
        .add_batch_definition_whole_dataframe("touched")
    )
    suite = context.suites.add(gx.ExpectationSuite(name=name))
    for expectation in expectations:
        suite.add_expectation(expectation)

    batch = batch_definition.get_batch(batch_parameters={"dataframe": table.to_pandas()})
    outcome = batch.validate(suite)
    failed = [
        f"{r.expectation_config.type}({r.expectation_config.kwargs.get('column', '')})"
        for r in outcome.results
        if not r.success and r.expectation_config is not None
    ]
    return _result(
        "DQ-02",
        Severity.BLOCK,
        bool(outcome.success),
        subject,
        f"{len(outcome.results)} expectations on {table.num_rows} rows"
        + (f"; failed: {', '.join(failed)}" if failed else ""),
        rows=table.num_rows,
        expectations=len(outcome.results),
        failed=failed,
    )


# ---------------------------------------------------------------- branch validation


def validate_ingest_branch(
    repo: lakefs.Repository,
    branch_id: str,
    *,
    default_branch: str = "main",
    now: datetime | None = None,
) -> ValidationReport:
    """Run DQ-01, DQ-02, DQ-08 and DQ-09 on everything `branch_id` adds relative to main."""
    main = repo.branch(default_branch)
    branch = repo.branch(branch_id)
    results: list[CheckResult] = []

    for path in changed_objects(main, branch, f"{BRONZE_GP_PREFIX}/"):
        group = group_of(path)
        current = get_object(branch, path)
        previous_path = latest_bronze_path(main, group)
        previous = get_object(main, previous_path) if previous_path else None

        results.extend(check_payload(group, current, previous))
        try:
            current_ids = catalog_numbers(current)
        except ValueError:
            continue  # unreadable payload, already failed DQ-01: nothing to compare
        previous_ids = catalog_numbers(previous) if previous is not None else None
        if previous_ids is not None:
            results.append(check_disappearances(group, current_ids, previous_ids))
        results.append(check_six_digit(group, current_ids, previous_ids, tolerance=COUNT_TOLERANCE))

    gp_bronze = bool(changed_objects(main, branch, f"{BRONZE_GP_PREFIX}/"))
    silver_paths = [
        p
        for p in changed_objects(main, branch, f"{SILVER_GP_PREFIX}/")
        if p.endswith("/data.parquet")
    ]
    if gp_bronze or silver_paths:
        silver = pa.concat_tables(
            [SCHEMA.empty_table()]
            + [from_parquet(get_object(branch, p), SCHEMA) for p in silver_paths]
        )
        results.append(check_silver_expectations(silver))

    for path in changed_objects(main, branch, f"{BRONZE_SATCAT_PREFIX}/"):
        previous_path = latest_object(main, f"{BRONZE_SATCAT_PREFIX}/", ".csv")
        previous = get_object(main, previous_path) if previous_path else None
        results.extend(check_satcat_payload(get_object(branch, path), previous))
    if SILVER_SATCAT_PATH in changed_objects(main, branch, "silver/satcat/"):
        satcat = from_parquet(get_object(branch, SILVER_SATCAT_PATH), SATCAT_SCHEMA)
        results.append(check_satcat_expectations(satcat))

    history_bronze = changed_objects(main, branch, f"{BRONZE_HISTORY_PREFIX}/")
    if history_bronze:
        results.extend(check_history_payloads(_history_responses(branch, history_bronze)))
    history_paths = changed_objects(main, branch, f"{SILVER_HISTORY_PREFIX}/")
    if history_paths:
        history = pa.concat_tables(
            [from_parquet(get_object(branch, p), SCHEMA) for p in history_paths]
        )
        results.append(check_silver_expectations(history, HISTORY_GROUP))

    return ValidationReport(
        run_id=branch_id,
        base_ref=main.head.get_commit().id,
        checked_at=now or datetime.now(UTC),
        results=results,
    )


def latest_ingest_branch(repo: lakefs.Repository) -> str:
    """Newest ingest branch of any source, by the run time in its name."""
    runs = [
        (parsed[1], branch.id)
        for branch in repo.branches(prefix="ingest-")
        if (parsed := parse_run_id(branch.id)) is not None
    ]
    if not runs:
        raise LookupError("no ingest-{source}-{timestamp} branches")
    return max(runs)[1]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m validate.checks", description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--branch")
    target.add_argument("--latest", action="store_true", help="newest ingest-* branch")
    args = parser.parse_args(argv)

    settings = LakeSettings()
    repo = ensure_repository(make_client(settings), settings)
    branch_id = args.branch or latest_ingest_branch(repo)
    report = validate_ingest_branch(repo, branch_id)

    print(f"{branch_id}: {'PASSED' if report.passed else 'BLOCKED'} ({report.summary()})")
    for r in report.results:
        status = "ok  " if r.passed else ("FAIL" if r.severity is Severity.BLOCK else "warn")
        print(f"  {status} {r.check} {r.subject}: {r.detail}")
    return 0 if report.passed else 1


def changed_objects(main: lakefs.Branch, branch: lakefs.Branch, prefix: str) -> list[str]:
    """Objects added or changed on `branch` since it left main (three-dot diff)."""
    return sorted(
        change.path
        for change in main.diff(branch, prefix=prefix)
        if change.path_type == "object" and change.type in {"added", "changed"}
    )


def _history_responses(
    branch: lakefs.Branch, paths: Sequence[str]
) -> Iterator[tuple[HistoryResponse, bytes]]:
    """Read the responses one at a time; together they are too large to hold in memory."""
    for path in paths:
        metadata = branch.object(path).stat().metadata or {}
        response = HistoryResponse(
            name=path.removeprefix(f"{BRONZE_HISTORY_PREFIX}/"),
            norad_ids=frozenset(int(i) for i in metadata["norad_ids"].split(",")),
            start=date.fromisoformat(metadata["epoch_start"]),
            end=date.fromisoformat(metadata["epoch_end"]),
        )
        yield response, get_object(branch, path)


def catalog_numbers(payload: bytes) -> set[int]:
    """Catalog numbers in an OMM JSON download."""
    ids: set[int] = set()
    for record in load_omm_json(payload):
        try:
            ids.add(int(record["NORAD_CAT_ID"]))
        except (KeyError, TypeError, ValueError):
            continue  # unparseable ids are already quarantined by the parser
    return ids


def _satcat_ids(payload: bytes) -> set[int]:
    """Catalog numbers in a SATCAT CSV (parsed rows only; rejected rows are quarantined)."""
    table = parse_satcat_csv(payload, snapshot_ts=datetime.now(UTC)).table
    return {int(i) for i in table.column("norad_id").to_pylist() if i is not None}


def _listed(ids: list[int]) -> str:
    more = f" (+{len(ids) - MAX_LISTED_IDS} more)" if len(ids) > MAX_LISTED_IDS else ""
    return ", ".join(str(i) for i in ids[:MAX_LISTED_IDS]) + more


def _six_digit(ids: set[int]) -> int:
    return sum(1 for i in ids if i >= SIX_DIGIT_THRESHOLD)


def _result(
    check: str, severity: Severity, passed: bool, subject: str, detail: str, **observed: Any
) -> CheckResult:
    return CheckResult(check, severity, passed, subject, detail, observed)


if __name__ == "__main__":
    sys.exit(main())
