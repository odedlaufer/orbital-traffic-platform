# ADR-0005: Publish only derived results, never raw Space-Track data

- **Status:** Accepted
- **Date:** 2026-11-29 (written down on 2026-12-20)
- **Requirements:** PRD sources, goal 1

## Context

The catalog comes from Space-Track (ADR-0006), which needs a free account. Space-Track grants
blanket approval to redistribute basic space situational awareness data with citation, but its user
agreement also forbids passing on data or derived analysis without approval
(`docs/data-sources.md`). The project is public: its code, README and reports are meant to be seen.

## Decision

The conservative reading of the agreement.

- **Raw Space-Track records never leave the local lake.** Bronze and silver stay in lakeFS on the
  laptop; `data/` and the lake's storage are not in the repository.
- **Published are derived aggregates and conjunction results only**, such as counts, rates,
  distributions, benchmark numbers and the comparison with SOCRATES, with citation.
- **The API and the globe run locally** and are not hosted; the README shows only a recording of
  the globe.
- **Published outputs credit** CelesTrak, Space-Track.org (18th/19th Space Defense Squadron data),
  NOAA SWPC, GFZ Potsdam and NASA SPDF, and state that results are analytical, not operational.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Publish the catalog with citation, under the blanket approval | Conflicts with the user agreement's clause on passing on data. Rejected. |
| Ask Space-Track for approval | Would allow more; not asked so far. |
| CelesTrak only, which may be redistributed with credit | Misses about half the catalog (ADR-0006). Rejected. |

## Consequences

- Anyone can read the code and the results, but needs their own Space-Track account to run the
  platform (README, Run it).
- Test data in the repository is CelesTrak files (`tests/fixtures/celestrak`) and objects made up in
  code; the Space-Track client is tested with a mocked HTTP layer.
