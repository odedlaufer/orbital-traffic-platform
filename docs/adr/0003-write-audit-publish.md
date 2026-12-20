# ADR-0003: Write-audit-publish via lakeFS branches and merges

- **Status:** Accepted
- **Date:** 2026-11-29 (written down on 2026-12-20)
- **Requirements:** FR-WAP1 to FR-WAP4, CH-3

## Context

A catalog arrives every two hours. A bad one, cut off or with impossible orbits, must not reach
anything that reads the data: the screening, the reports, the API. Checks that run after the data
is already in place can only report the damage.

## Decision

Every ingest writes to its own lakeFS branch, and only a checked branch is merged into `main`.
Everything downstream reads `main` only.

- **Write.** An ingest creates the branch `ingest-{source}-{YYYYMMDDTHHMMSSZ}` from `main` and
  writes the raw response (bronze) and the parsed tables (silver) there.
- **Audit** (`validate/publish.py`). Physics checks run on every silver partition the branch
  touched; rows that cannot be an orbit are moved to
  `silver/gp_quarantine/physics/{run_id}.parquet`, and the merge still proceeds (CH-3). Then the
  run-level checks run (DQ-01, DQ-02, DQ-08, DQ-09). The report is committed on the branch as
  `_reports/validation/{run_id}.json`, next to the data it judged.
- **Publish.** If no blocking check failed, the branch is merged into `main`, with the run id and
  the check summary in the merge commit. Otherwise the branch is kept, unmerged, for inspection.
- **Announce.** A merge that changed the live elements sends `catalog.merged` with the merge commit
  on NATS JetStream; the screening starts from that event.
- **Clean up** (`validate/cleanup.py`, daily at 03:41 UTC). Merged branches are deleted; a blocked
  branch older than 7 days is deleted too, and its report stays in the commit log.
- **Reproduce** (FR-WAP4). A screening reads one commit of `main` and records it as
  `source_commit`; it publishes the same way, on its own branch.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Write to the live tables, check afterwards | A bad catalog is read before the checks finish. Rejected. |
| A staging folder, copied over when checks pass | The copy is not atomic, and nothing records which data a result was computed from. Rejected. |
| Table formats with versions (Delta, Iceberg) | Versions per table, not one commit across bronze, silver and reports together; the PRD's stack table chose lakeFS for its branches and commits. Rejected. |

## Consequences

- `main` only ever holds checked data, and every result can name the commit it came from.
- A blocked run leaves a branch with its data and report, which can be read until the cleanup.
- lakeFS keeps every merged version. Freeing their disk space needs lakeFS's garbage collection,
  which in the open-source version is a Spark job; it is not set up.
