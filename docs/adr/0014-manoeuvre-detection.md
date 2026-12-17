# ADR-0014: Finding manoeuvres, with debris as the test

- **Status:** Accepted
- **Date:** 2026-12-16
- **Requirements:** FR-AN2, DQ-13

## Context

Operators do not publish their manoeuvres, but they leave a step in the orbit. The step has to be
told apart from drag (which storms can double), from noise, and from single bad element sets.

## Decision

For every two consecutive element sets of an object between 300 and 2,000 km:

1. The usual loss of height is the median rate of the 15 steps around it. It can only be a loss, and
   at most 2.5 times what drag does to this object at that altitude. How much that is comes from the
   object's own history, compared with typical debris. Without this limit, weeks of steady lowering
   would look usual.
2. What is left is a manoeuvre if it is more than 6 times the noise of the object's own orbits and
   at least 30 m, plus 1.5 times the usual loss as room for storms. A loss must also exceed the drag
   of a typical object: a satellite that holds its height starts to sink when its engine stops, and
   that is not lowering. For the inclination it is 6 times the noise and at least 0.02 degrees.
3. It must last: the medians of the 3 element sets before and after must differ by at least half of
   it. A bad element set jumps back.
4. Steps of one kind within 1.5 days are one manoeuvre. The kind (raise, lower, plane change) comes
   from the change that exceeds its limit by more.

**The detector does not know the type of the object.** Debris and rocket bodies have no engine, so
everything found there is a false alarm. Their flagged share is check DQ-13 (below 1%, a warning)
and is published in `gold/manoeuvre_quality`.

## Limits, before and after real data

The first limits were set on made-up orbits. On the real history they gave 7 false raises in 176
objects without an engine, but 67 of 125 pieces of debris had some false alarm. Two limits were wrong:

- **Drag.** One curve was meant to cover the lightest objects. Real fragments sink up to 1.1 km per
  day at 600 km, seven times as fast as assumed, and were reported as lowering. Now every object is
  compared with its own past.
- **Inclination.** Half of the plane changes, of debris and of satellites alike, were below 0.007
  degrees, just above the limit of 0.005. The limit is now 0.02 degrees.

With the corrected limits, on the same two years:

| Kind of object | Objects | Raises | Lowerings | Plane changes | Steps flagged |
| --- | --- | --- | --- | --- | --- |
| Starlink | 169 | 2,492 | 762 | 9 | 4.2% |
| Other active satellites | 83 | 576 | 154 | 4 | 0.9% |
| Space stations | 2 | 52 | 2 | 0 | 1.3% |
| Debris and rocket bodies | 176 | 9 | 34 | 2 | 0.025% |

The debris was used to correct the limits, so its share of false alarms is a little optimistic.

On made-up orbits the detector now finds 23 or 24 of 24 reboosts of a space station, about 80% of
raises of 150 m every 5 days, nearly all raises of 50 m, and the start of a controlled descent.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| One fixed limit for all objects | Noise differs by a factor of ten or more between objects. Rejected. |
| Compare SGP4 predictions with the next element set | More sensitive along the orbit, but it needs a limit per object and altitude as well, and drag errors grow the same way. May follow. |
| Train a classifier | There are no published manoeuvres to train on for most satellites. Rejected. |

## Consequences

- Satellites that thrust a little all the time to hold their height, as many Starlinks do, are not
  found: there is no step.
- A controlled descent is found when it begins. Once it lasts for weeks it may count as drag.
- Lowering by less than the typical drag (about 0.15 km per day at 550 km) is not found.
- Only the 463 objects of the history sample are searched.
