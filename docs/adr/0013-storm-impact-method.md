# ADR-0013: Measuring how storms pull objects down

- **Status:** Accepted
- **Date:** 2026-12-16
- **Requirements:** FR-SW5, FR-AN3, FR-AN4

## Context

A geomagnetic storm heats the upper atmosphere. It expands, objects in low orbits meet more air and
sink faster. We want one number: how many times faster, by altitude and strength of the storm.
Three things can fake or hide it: satellites that steer, the slow change of solar activity and
altitude over two years, and the noise of the element sets.

## Decision

- **Height** is the semi-major axis, which does not swing with the position on the orbit. Element
  sets are interpolated to fixed times, not over gaps of more than 2 days. Single element sets far
  from their neighbours are dropped.
- **Only debris and rocket bodies** are compared. They cannot steer.
- **A storm** is a run of 3-hour periods with Kp 5- or more (NOAA level G1). Breaks of up to a day
  belong to it. Kp comes from GFZ.
- **Each object is compared with itself:** the height lost in the 3 days after a storm began against
  its loss per day on calm days up to 15 days before and after. Solar activity and altitude hardly
  change in that time. A day is calm if Kp stays below 4, also the day before, and no storm was in
  the 3 days before it.
- **Medians per storm, then the sum over storms.** A few tumbling objects cannot dominate.
- **The 95% interval** comes from drawing the storms again at random. Objects in one storm see the
  same atmosphere, so they are not independent; storms are.
- **Control:** the same calculation on calm stretches of 3 days. It must give 1, and it is published
  with the results.
- Altitude bands where objects lose less than 0.5 m per calm day are left out; there the noise is
  larger than the loss.

The length of the effect (3 days) was fixed before looking at real data. `gold/storm_response` has
the factor for every day from 5 before to 10 after, so the choice can be judged.

## Test of the method

On made-up catalogs of 175 objects over two years, with noise, a 27-day solar cycle and storms that
speed up the loss by 1.2, 1.5 and 2.2, it finds about 1.15, 1.45 and 2.05 between 400 and 700 km, and
0.97 to 1.03 for the control. It is slightly low, because element sets are half a day apart and blur
the edges of a storm. So the results are rather too small than too large.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Correlate Kp with the loss per day over two years | Both follow the solar cycle and the altitude, so they correlate anyway. Rejected. |
| B* or the mean motion derivative of the element sets | Fitted parameters that absorb other errors. Rejected. |
| Compare storm days with calm days of other objects | The shape and weight of the objects differ by more than the effect. Rejected. |

## Consequences

- The result covers the 463 objects of the history sample and their two years. The strongest storm
  in it is that of 12 November 2025.
- Operators' orbit fits span several days, so a storm appears a little late and smoothed.
