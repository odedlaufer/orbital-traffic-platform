"""Screen the newest merged catalog for close approaches and show the result (FR-SCR1 to SCR5).

`python -m screening.run` reads one lakeFS commit, screens every object whose perigee is below
2,000 km and prints what it found. It does not write anything yet.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass

import pyarrow as pa
import pyarrow.compute as pc

from analytics.population import AnalyticsError, Inputs, read_inputs
from ingest.lake import LakeSettings, ensure_repository, make_client
from screening.engine import Catalog, Counts, Screener, Settings

MAX_PERIGEE_KM = 2_000.0
CO_ORBITING_KMS = 0.1  # docked or flying in formation, not passing by
SHOWN = 15


@dataclass(frozen=True)
class Screening:
    conjunctions: pa.Table
    counts: Counts
    objects: int
    seconds: float


def select_objects(inputs: Inputs) -> pa.Table:
    """Objects to screen: perigee in LEO, elements not stale, not re-entering, not decayed."""
    elements = inputs.elements
    gone = inputs.satcat.filter(pc.is_valid(inputs.satcat.column("decay_date")))
    keep = pc.and_(
        pc.less(elements.column("perigee_km"), pa.scalar(MAX_PERIGEE_KM)),
        pc.invert(pc.or_(elements.column("stale"), elements.column("reentering"))),
    )
    decayed = pc.is_in(elements.column("norad_id"), value_set=gone.column("norad_id"))
    return elements.filter(pc.and_(keep, pc.invert(decayed)))


def screen(elements: pa.Table, settings: Settings) -> Screening:
    started = time.perf_counter()
    screener = Screener(Catalog.from_table(elements), settings)
    conjunctions, counts = screener.screen(range(settings.steps))
    return Screening(conjunctions, counts, elements.num_rows, time.perf_counter() - started)


def print_screening(result: Screening, settings: Settings, inputs: Inputs) -> None:
    rows = result.conjunctions.sort_by("miss_km")
    passing = rows.filter(pc.greater(rows.column("rel_speed_kms"), pa.scalar(CO_ORBITING_KMS)))
    counts = result.counts
    print(f"screening from {settings.start:%Y-%m-%d %H:%M} UTC, {settings.hours:g} h ahead")
    print(f"  catalog {inputs.gp_snapshot}, lakeFS commit {inputs.commit_id[:12]}")
    print(
        f"  {result.objects} objects, {counts.steps} steps of {settings.step_s:g} s, "
        f"{result.seconds:.0f} s on one core"
    )
    print(
        f"  {counts.pairs} pairs searched, {counts.candidates} refined, "
        f"{counts.lost_objects} objects lost to decay"
    )
    print(
        f"  {rows.num_rows} approaches within {settings.report_km:g} km: {passing.num_rows} "
        f"passing, {rows.num_rows - passing.num_rows} flying together"
    )
    for limit in (1.0, 0.1):
        count = passing.filter(pc.less(passing.column("miss_km"), pa.scalar(limit))).num_rows
        print(f"  {count} passing within {limit:g} km")
    names = dict(
        zip(
            inputs.satcat.column("norad_id").to_pylist(),
            inputs.satcat.column("object_name").to_pylist(),
            strict=True,
        )
    )
    print("  closest passes (analytical, not for operational use):")
    for row in passing.slice(0, SHOWN).to_pylist():
        one, other = row["primary_id"], row["secondary_id"]
        print(
            f"    {row['tca']:%m-%d %H:%M:%S} {row['miss_km'] * 1000:6.0f} m "
            f"{row['rel_speed_kms']:5.1f} km/s  {one} {names.get(one) or '?'} / "
            f"{other} {names.get(other) or '?'}"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m screening.run", description=__doc__)
    parser.add_argument("--hours", type=float, default=72.0, help="how far ahead (default: 72)")
    args = parser.parse_args(argv)

    lake = LakeSettings()
    repo = ensure_repository(make_client(lake), lake)
    commit_id = repo.branch(lake.default_branch).head.get_commit().id
    try:
        inputs = read_inputs(repo.ref(commit_id), commit_id)
    except AnalyticsError as exc:
        print(exc, file=sys.stderr)
        return 1
    settings = Settings(start=inputs.taken_at, hours=args.hours)
    print_screening(screen(select_objects(inputs), settings), settings, inputs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
