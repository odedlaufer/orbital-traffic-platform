"""Screen the newest merged catalog for close approaches (FR-SCR1 to FR-SCR7).

`python -m screening.run` reads one lakeFS commit, screens every object whose perigee is below
2,000 km on all cores, checks the result and merges it into main. With `--hours` it screens a
shorter or longer window and only prints what it found.

The `screening` flow runs it with `--if-new` after every `catalog.merged` event. The event only
says that something was merged: the run takes the newest commit of main, and does nothing if that
catalog was screened before. So a repeated event, or a backlog of them, costs one screening.

Exit codes: 0 done, or screened before; 1 nothing to screen, or blocked by a check.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from analytics.population import AnalyticsError, Inputs, read_inputs
from ingest.lake import LakeSettings, ensure_repository, make_client
from screening.engine import Settings
from screening.marker import ScreeningMarker
from screening.marker import write as write_marker
from screening.pairs import label_pairs
from screening.parallel import Screening, screen
from screening.publish import CO_ORBITING_KMS, Published, publish, screened_before

MAX_PERIGEE_KM = 2_000.0
HORIZON_HOURS = 72.0
SHOWN = 15


def in_scope(elements: pa.Table, satcat: pa.Table) -> pa.ChunkedArray[Any]:
    """Objects to screen: perigee in LEO, elements not stale, not re-entering, not decayed."""
    gone = satcat.filter(pc.is_valid(satcat.column("decay_date")))
    keep = pc.and_(
        pc.less(elements.column("perigee_km"), pa.scalar(MAX_PERIGEE_KM)),
        pc.invert(pc.or_(elements.column("stale"), elements.column("reentering"))),
    )
    decayed = pc.is_in(elements.column("norad_id"), value_set=gone.column("norad_id"))
    scope: pa.ChunkedArray[Any] = pc.and_(keep, pc.invert(decayed))
    return scope


def select_objects(inputs: Inputs) -> pa.Table:
    return inputs.elements.filter(in_scope(inputs.elements, inputs.satcat))


def print_screening(result: Screening, settings: Settings, inputs: Inputs) -> None:
    rows = result.conjunctions.sort_by("miss_km")
    passing = rows.filter(pc.greater(rows.column("rel_speed_kms"), pa.scalar(CO_ORBITING_KMS)))
    counts = result.counts
    print(f"screening from {settings.start:%Y-%m-%d %H:%M} UTC, {settings.hours:g} h ahead")
    print(f"  catalog {inputs.gp_snapshot}, lakeFS commit {inputs.commit_id[:12]}")
    print(
        f"  {result.objects} objects, {counts.steps} steps of {settings.step_s:g} s, "
        f"{result.seconds:.0f} s on {result.workers} worker{'s' if result.workers > 1 else ''}"
    )
    print(
        f"  {counts.pairs} pairs searched, {counts.candidates} refined, "
        f"{counts.lost_objects} objects lost to decay"
    )
    print(
        f"  {rows.num_rows} approaches within {settings.report_km:g} km: {passing.num_rows} "
        f"passing, {rows.num_rows - passing.num_rows} flying together"
    )
    counted = passing.filter(pc.is_null(passing.column("constellation")))
    print(
        f"  {passing.num_rows - counted.num_rows} of the passes are within one constellation and "
        "not counted below: its satellites steer, SGP4 assumes they do not (ADR-0011)"
    )
    for limit in (settings.report_km, 1.0, 0.1):
        count = counted.filter(pc.less_equal(counted.column("miss_km"), pa.scalar(limit))).num_rows
        print(f"  {count} passing within {limit:g} km")
    names = dict(
        zip(
            inputs.satcat.column("norad_id").to_pylist(),
            inputs.satcat.column("object_name").to_pylist(),
            strict=True,
        )
    )
    print("  closest passes (analytical, not for operational use):")
    for row in counted.slice(0, SHOWN).to_pylist():
        one, other = row["primary_id"], row["secondary_id"]
        print(
            f"    {row['tca']:%m-%d %H:%M:%S} {row['miss_km'] * 1000:6.0f} m "
            f"{row['rel_speed_kms']:5.1f} km/s  {one} {names.get(one) or '?'} / "
            f"{other} {names.get(other) or '?'}"
        )


def print_published(published: Published) -> None:
    rows = published.stats.to_pylist()
    kinds = sorted({r["pair_kind"] for r in rows})
    passes = {(r["from_hour"], r["pair_kind"]): r["passes"] for r in rows}
    close = {(r["from_hour"], r["pair_kind"]): r["passes_within_1km"] for r in rows}
    hours = sorted({r["from_hour"] for r in rows})
    print("  passes (within 1 km) per 12 hours of look-ahead:")
    print(f"    {'':34s}" + "".join(f"{f'+{hour} h':>15s}" for hour in hours))
    for kind in kinds:
        cells = (f"{passes.get((h, kind), 0)} ({close.get((h, kind), 0)})" for h in hours)
        print(f"    {kind:34s}" + "".join(f"{cell:>15s}" for cell in cells))
    for check in published.report.results:
        print(f"  {'ok  ' if check.passed else 'FAIL'} {check.check} {check.detail}")
    if published.merge_commit is None:
        print(f"  NOT MERGED: branch {published.run_id} is kept")
    else:
        print(f"  merged into main as {published.merge_commit}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m screening.run", description=__doc__)
    parser.add_argument("--hours", type=float, help="other window than 72 h; prints only")
    parser.add_argument("--workers", type=int, help="cores to use (default: all)")
    parser.add_argument(
        "--if-new", action="store_true", help="do nothing if this catalog was screened before"
    )
    args = parser.parse_args(argv)

    lake = LakeSettings()
    repo = ensure_repository(make_client(lake), lake)
    commit_id = repo.branch(lake.default_branch).head.get_commit().id
    ref = repo.ref(commit_id)
    try:
        inputs = read_inputs(ref, commit_id)
    except AnalyticsError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.if_new and screened_before(ref, inputs):
        print(f"nothing new: catalog {inputs.gp_snapshot} was screened before")
        return 0
    settings = Settings(start=inputs.taken_at, hours=args.hours or HORIZON_HOURS)
    started = ScreeningMarker(catalog=inputs.gp_snapshot, started_at=datetime.now(UTC))
    write_marker(started)
    outcome = "failed"
    try:
        result = screen(select_objects(inputs), settings, args.workers)
        result = replace(result, conjunctions=label_pairs(result.conjunctions, inputs.satcat))
        print_screening(result, settings, inputs)
        if args.hours:
            print("  not published: --hours is for trying things out")
            outcome = "not published"
            return 0
        published = publish(repo, inputs, settings, result)
        print_published(published)
        outcome = "published" if published.merge_commit else "blocked"
        return 0 if published.merge_commit else 1
    finally:
        write_marker(
            started.model_copy(update={"finished_at": datetime.now(UTC), "outcome": outcome})
        )


if __name__ == "__main__":
    sys.exit(main())
