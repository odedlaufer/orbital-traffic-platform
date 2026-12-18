# ADR-0004: Screening parameters: 30 s steps and 5 km, confirmed with SOCRATES

- **Status:** Accepted
- **Date:** 2026-12-17
- **Requirements:** FR-SCR3 to FR-SCR5, VAL-3, BM-4, open question Q4

## Context

ADR-0009 chose 30-second steps, a reported distance of 5 km and a margin of 1 km from measurements on
a made-up catalog. SOCRATES now allows a check on the real one
([comparison](../validation.md)).

## Decision

Keep all three:

- **30 s steps.** Steps of 60 and 120 s find the same SOCRATES events, but take longer and need more
  memory.
- **5 km reported.** This is the limit of SOCRATES, so its whole list can be used to test ours.
- **1 km margin** for the straight-line filter. No event was lost with it, even at 120 s, where the
  relative path has four times as long to bend.

## Measurements

`make benchmark-step-size` on an Apple M4 Pro with 4 workers: the SOCRATES report of 2026-12-15
22:53 UTC, 72 hours, events with the same element sets on both sides.

| Step | SOCRATES events found | Our approaches within 5 km | Runtime | Memory of the largest worker |
| --- | --- | --- | --- | --- |
| **30 s** | 70,201 of 70,201 | 246,595 | **56.9 s** | **658 MB** |
| 60 s | 70,201 of 70,201 | 246,594 | 67.5 s | 949 MB |
| 120 s | 70,201 of 70,201 | 246,595 | 116.1 s | 1,689 MB |

The approach that 60 s does not have is between 49071 and 49072, which fly side by side: their
distance stays between 0.650 and 0.651 km for the five minutes around it. It is no pass that a longer
step overlooks.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| 60 s step (PRD) | Same events, 19% slower and 44% more memory. Rejected. |
| 120 s step | Same events, twice as slow and 2.6 times the memory. Rejected. |

## Consequences

- Open question Q4 is answered: 60 s is enough to find every event with this method, but not faster.
- The benchmark can be repeated with any saved report. It prints the lakeFS commit it used, because
  the result depends on the element sets that are in the lake.
