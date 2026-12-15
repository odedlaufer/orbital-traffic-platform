# ADR-0011: Passes within a constellation are reported separately

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-SCR6, FR-AN5

## Context

The first published run (catalog 20261215T121705Z, 29,877 objects, 72 hours) was split by
look-ahead and kind of pair, by name and type only, so dead satellites count as satellites. Each
cell is passes within 5 km, and of those within 1 km:

| Pair | 0–12 h | 24–36 h | 60–72 h | Within 1 km, whole run |
| --- | --- | --- | --- | --- |
| Starlink / Starlink | 11,792 (83) | 16,246 (639) | 40,334 (4,332) | 7.4% |
| other satellite / Starlink | 5,352 (219) | 5,377 (202) | 5,332 (210) | 4.0% |
| debris / debris | 4,429 (189) | 4,562 (183) | 4,490 (177) | 4.0% |
| other satellite / debris | 2,833 (112) | 2,857 (107) | 2,725 (94) | 3.9% |
| other satellite / other satellite | 1,626 (66) | 1,492 (60) | 1,605 (69) | 4.0% |
| debris / Starlink | 995 (40) | 982 (34) | 872 (37) | 3.9% |

Objects that pass at random come within 1 km in (1/5)² = 4% of their passes within 5 km. Five of the
six kinds do, at every look-ahead. Passes between two Starlinks start far below that (0.7%) and grow
to 10.7%: the satellites are kept apart, and SGP4 lets them drift because it does not know they
steer. They were 60% of all passes and 13 of the 15 closest.

## Decision

- Every approach gets a `pair_kind`, and a `constellation` if both satellites keep station in the
  same one. Nothing is removed from `gold/conjunctions`.
- Passes with a `constellation` are not part of the headline counts and the list of closest passes.
- This applies to constellations with fixed places for their satellites: Starlink, OneWeb, Qianfan,
  Guowang, Amazon Kuiper, Iridium and Globalstar (`keeps_station` in
  `analytics/sql/constellation_names.sql`).
- Both satellites must be active in SATCAT. A dead satellite among its neighbours does not steer,
  so its passes count.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Shorter horizon for these pairs | Even the first 12 hours are distorted: the rate already grows between 0 and 24 hours. Rejected. |
| Remove them | Hides what was found, and SOCRATES computes from the same element sets: the comparison needs every pair. Rejected. |
| Use the operators' own orbit predictions | The right data for this; out of scope for now. |

## Consequences

- Satellites that are active but still raising or lowering their orbit count as keeping station.
- The breakdown is stored with every run, so a constellation that starts to drift in the results is
  visible.
- The flat 4% says that the rates are plausible, not that each predicted distance is right. The
  comparison with SOCRATES (Phase 5) tests single events.
