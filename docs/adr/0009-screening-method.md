# ADR-0009: Screening method: 30 s steps, speed-sized search, straight-line filter

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-SCR2 to FR-SCR5, open question Q4
- **Amends:** PRD §4 (60 s coarse step, 10 km coarse threshold) and FR-SCR2 (shell pre-filter)

## Context

Screening must find every pair of about 30,000 objects that comes within 5 km in the next 72 hours.
The PRD samples positions every 60 s and keeps pairs closer than 10 km. Objects in LEO close at up
to 15 km/s, so a pair can be 450 km apart at both samples and still collide in between; a 10 km
radius misses nearly all encounters (see the primer).

## Decision

For every 30 s step:

1. Propagate all objects with SGP4 (`SatrecArray`).
2. Search a k-d tree with radius 5 km + 1 km margin + the distance that the two fastest objects of
   that step close in 15 s, about 250 to 300 km. No pair can pass unseen.
3. Assume straight relative motion for ±15 s and drop pairs that stay beyond 6 km. Two nearby
   objects feel nearly the same gravity, so their relative path bends very little in that time.
4. Refine the rest with SGP4: Newton's method for passing objects, bisection for objects that fly
   together, where the relative speed is too small for Newton's method.

A step reports the approaches nearest to it, so ranges of steps are independent work units (one
Ray task each) and their results only need to be deduplicated at the range borders.

## Measurements

A made-up catalog of 29,385 objects with the altitude distribution of the real one, on one core of
a 2-core cloud machine:

| Step | Radius* | Pairs per step | Search and propagation for 72 h |
| --- | --- | --- | --- |
| 10 s | 84 km | 4 thousand | 17 min |
| 20 s | 163 km | 19 thousand | 9 min |
| **30 s** | 242 km | 51 thousand | **7 min** |
| 60 s | 479 km | 291 thousand | 6 min |
| 120 s | 953 km | 1.6 million | 8 min |

\* sized for circular orbits; the radius used is slightly larger because some objects on
elliptical orbits are faster.

Over 30 minutes of that catalog the method found all 3,986 approaches that a search at every second
found, at 30 s, 60 s and 120 s. 30 s is nearly as fast as 60 s, with a four times smaller error of
the straight-line assumption and a fifth of the pairs in memory.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Shell pre-filter (FR-SCR2) | Halves the pairs after the tree search, but the straight-line filter costs about as much and removes far more. It also needs its own margin for short-period variations. Not used; BM-1 confirms it: 143 s with the filter, 149 s without, on the real catalog. |
| 60 s step | Same speed, larger error and more memory. Rejected. |
| Skip the straight-line filter | Every pair from the tree would need SGP4 refinement, hundreds of millions per run. Rejected. |

## Consequences

- One core meets the 30-minute target. Ray is used for speed-up and scaling (BM-2), not to make
  the screening possible.
- ADR-0004 still sets the reported threshold after the comparison with SOCRATES; BM-4 repeats the
  step-size comparison on real data.
- SGP4 can report no error for an object that has come down and still give it a speed of millions of
  km/s. The search distance follows the two fastest objects, so a single one of them would pair
  every object with every other one (7 GB per worker). Objects above escape speed are left out of
  the step and counted as lost.
- Objects that fly together or are docked produce an approach at every swing. They are told apart
  by a relative speed below 0.1 km/s.
