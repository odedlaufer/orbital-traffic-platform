# ADR-0006: Space-Track `gp` as the catalog source

- **Status:** Accepted
- **Date:** 2026-11-29
- **Requirements:** PRD goal 1, open question Q2, FR-CAT1, FR-SCR1, VAL-1
- **Amends:** PRD §4 sources table (current catalog snapshots)

## Context

The PRD planned current catalog snapshots from CelesTrak GP groups ("active + debris + rocket
bodies") and left open which groups cover the catalog without overlap (Q2).

Answering Q2 showed that no combination of CelesTrak groups covers the catalog. CelesTrak's
SATCAT statistics (2026-11-29) count about 30,600 tracked objects: about 15,400 active
satellites, 2,800 dead satellites, 2,200 rocket bodies and 10,200 debris. The `active` group
holds the active payloads only; debris is published only as a few event groups (Cosmos 2251,
Iridium 33, Fengyun-1C, Cosmos 1408); dead satellites and rocket bodies are in no group, and
CelesTrak documents no all-objects query.

With CelesTrak alone, screening would never see about half the catalog, mostly debris and rocket
bodies, which is where payload conjunction risk concentrates. SOCRATES screens the full catalog,
so recall against it (VAL-3) would be meaningless.

## Decision

The scheduled catalog ingest uses Space-Track's `gp` class: one query returns the latest element
set of every object in orbit, in OMM JSON.

- Query: `class/gp/decay_date/null-val/epoch/>now-10/orderby/norad_cat_id/format/json`.
- Cadence: at most one `gp` query per hour (Space-Track guideline) at a random minute, never
  :00 or :59; our schedule is every 2 hours, matching the 18 SDS update rate.
- Branches: `ingest-spacetrack-{snapshot_id}`; bronze: `bronze/gp/spacetrack-gp/{snapshot_id}.json`.
- Raw Space-Track records stay in the local lake; only derived results are published (ADR-0005).

CelesTrak remains the source for SATCAT (FR-CAT5), SOCRATES (VAL-1) and supplemental groups, and
its OMM path stays as a cross-check and fallback.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| CelesTrak `active` + debris event groups | Covers about half the catalog; misses most debris, all rocket bodies and dead satellites. Rejected. |
| CelesTrak and Space-Track side by side, deduplicated | Most data, but two current-data sources disagreeing on epochs and element sets for the same objects adds work without adding coverage. Rejected for v1. |
| Space-Track `gp` (chosen) | Full catalog in one request, OMM, 6-digit safe; requires the free account we already have and strict rate limiting. |

## Consequences

- One request per cycle instead of many group requests; a single bronze snapshot of about
  30,000 objects (tens of MB of JSON) per cycle.
- The DQ-01 count check (±5%) and DQ-09 (6-digit count never drops) now compare full-catalog
  snapshots, which is what they were designed for.
- The Space-Track client must enforce the global limits (< 30 requests/min, < 300/hour), the
  per-class `gp` limit and session handling, and stop on any refusal, like the CelesTrak client.
- The ingest run becomes source-aware (`ingest-{source}-{ts}`); validation and cleanup match the
  generic `ingest-` prefix.
