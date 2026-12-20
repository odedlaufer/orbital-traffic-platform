# ADR-0002: OMM only, never TLE; catalog numbers as 64-bit integers

- **Status:** Accepted
- **Date:** 2026-11-29 (written down on 2026-12-20)
- **Requirements:** PRD goal 1, FR-CAT3, FR-CAT6

## Context

Orbit data comes in two formats. The Two-Line Element set (TLE) has five columns for the catalog
number, so it cannot hold numbers above 99,999. The Orbit Mean-Elements Message (OMM) has no such
limit. The 5-digit range ran out in July 2026, so every new object has a 6-digit number, and a
pipeline that parses TLEs silently loses all of them (`docs/data-sources.md`). On 2026-12-15, 1,660
objects in the catalog had a 6-digit number.

## Decision

- **OMM in JSON is the only orbit format read.** Space-Track's `gp` class and CelesTrak's GP queries
  are asked for `format/json`; `ingest/omm.py` reads both forms (numbers as numbers, or as strings).
  The SATCAT is read as CSV, which is 6-digit safe; its fixed-field form is not.
- **Catalog numbers are `int64`** in every table, so 6-digit numbers need nothing special.
- **TLE parsing is blocked in code**, by two checks that run with `make check`:
  - a ruff rule (`banned-api`) refuses imports of `sgp4.io`, `sgp4.exporter` and
    `skyfield.iokit.parse_tle_file`;
  - `tests/test_no_tle.py` refuses TLE entry points that are methods or URL parameters, such as
    `twoline2rv` or `FORMAT=tle`.
- **Every ingest reports the migration** (FR-CAT6): how many objects need 6 digits, and how many
  appeared or disappeared since the previous snapshot.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| TLE | Cannot represent objects numbered 100,000 or more; would drop every new object. Rejected. |
| Read both, prefer OMM | Keeps a TLE path that can come back into use unnoticed. Rejected. |

## Consequences

- The GP history uses Space-Track's `gp_history` class in OMM, not its yearly zip files, which hold
  TLEs only (ADR-0007).
- The propagators are given orbital elements directly: python-sgp4 through its OMM interface, the
  globe's Rust crate from the same elements (ADR-0016).
