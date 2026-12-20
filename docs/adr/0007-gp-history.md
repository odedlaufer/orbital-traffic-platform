# ADR-0007: GP history: a frozen sample of 463 objects

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-CAT7, FR-AN2 to FR-AN4, open question Q3
- **Amends:** PRD §4 scope (2 years of history for about 2,000 objects)

## Context

Manoeuvre detection, decay tracking and the storm analysis need past element sets. Space-Track's
`gp_history` class has them as OMM, under two rules that shape the design:

- the history of an object may be downloaded once, and must then be stored by the user;
- for many objects or long date ranges, Space-Track points to yearly zip files instead of the API.

Those zip files hold TLEs, which this project never parses (ADR-0002). No limit on objects or rows
per query is published. Repeated violations can end in account suspension, which would also stop
the live catalog (ADR-0006).

## Decision

Backfill a sample of **463 objects** over two years (2024-12-01 to 2026-12-01) through the API.

| Cohort | Objects | Used for |
| --- | --- | --- |
| Stations (ISS, Tiangong) | 2 | Known reboosts, to check manoeuvre detection |
| Starlink | 150 | Manoeuvres and drag in one altitude shell |
| Debris of four events (40 each, but only 3 of Cosmos 1408 are still in orbit) | 123 | Decay without manoeuvres; false alarms (DQ-13) |
| Rocket bodies | 50 | Decay of large objects |
| Re-entered during the window | 50 | Reentry detection |
| Other active payloads | 88 | Manoeuvres across altitudes |

- The whole orbit must be in LEO (apogee below 2,000 km). A low perigee alone would also admit
  rocket stages on transfer orbits, which meet the atmosphere only briefly.
- Within a cohort, objects are spread evenly over perigee altitude, so storm effects can be
  compared per altitude band. A cohort with too few objects is not filled up from another.
- The sample is picked once from SATCAT into `ingest/history_sample.csv` and frozen in Git. It can
  only be appended to: new rows lead to new queries, existing ones are never requested again.
- 50 objects and half a year per query makes 40 queries, sent one per minute in one session.
- The remaining queries are derived from the responses on disk, object by object. Every response
  is stored before the next query is sent. Any error stops the run; a human starts it again.
- A response that never arrived was not downloaded, so a later run may request it again.
- The responses are loaded through the same write-audit-publish gate as the live catalog, into
  their own table `silver/gp_history`, partitioned by month. The live table rewrites its recent
  partitions every two hours; a separate table means a backfill can never conflict with it.
- Raw responses are never published (ADR-0005).

## Alternatives considered

| Option | Assessment |
| --- | --- |
| 2,000 objects through the API (PRD) | Four times the volume, closer to what Space-Track asks users not to do. Can still be reached by appending to the sample. |
| Yearly zip files | What Space-Track suggests for bulk, but TLE only. Rejected (ADR-0002). |
| Collect history from the live catalog only | No extra requests, but two years until there are two years of data. |

## Consequences

- Results describe the sample, not the whole catalog; reports must say so.
- `silver/gp_history` and `silver/gp_elements` overlap for the last days of the window; readers
  that combine them deduplicate on (norad_id, epoch).
- `data/history/` is irreplaceable until its files are merged into lakeFS.
