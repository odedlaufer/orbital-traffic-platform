# Orbital primer

One page of orbital mechanics for readers new to orbits: what the catalog data contains, how
it becomes positions, and what "conjunction", "TCA" and "miss distance" mean in this project.

## What is in the catalog

The US Space Force tracks every object in Earth orbit larger than about 10 cm (payloads, rocket
bodies, debris) and publishes **general perturbations (GP) element sets**: a compact description
of each orbit at a moment called the **epoch**. Each object has a **catalog number** (NORAD ID).
The 5-digit range ran out in July 2026, so new objects get 6-digit numbers; the legacy
two-line element (TLE) format cannot hold them, which is why this project reads **OMM**
(Orbit Mean-Elements Message) only and stores catalog numbers as 64-bit integers (ADR-0002).

## The elements

| OMM field | Meaning | Unit |
| --- | --- | --- |
| `EPOCH` | Moment the elements describe | UTC |
| `MEAN_MOTION` | Revolutions per day; sets the orbit's size | rev/day |
| `ECCENTRICITY` | Shape: 0 = circle, close to 1 = very elongated | — |
| `INCLINATION` | Tilt of the orbit plane against the equator | deg |
| `RA_OF_ASC_NODE` (RAAN) | Where the orbit crosses the equator going north | deg |
| `ARG_OF_PERICENTER` | Where in the plane the lowest point (perigee) lies | deg |
| `MEAN_ANOMALY` | Where the object is along its orbit at the epoch | deg |
| `BSTAR` | Drag term: how strongly the atmosphere slows the object | 1/earth radii |

These are **mean** elements: averaged so that SGP4 (below) can add the short-term wobbles back.
They are not a snapshot of position and velocity, and they only make sense with SGP4.

## From mean motion to altitude

Kepler's third law links the orbital period to the size of the orbit. With mean motion *n* in
radians per second and Earth's gravitational parameter μ:

- semi-major axis: **a = (μ / n²)^(1/3)**
- period: **P = 1440 / n** minutes (n in rev/day)
- perigee altitude: **a(1 − e) − R⊕**, apogee altitude: **a(1 + e) − R⊕**

SGP4 uses the WGS-72 constants μ = 398,600.8 km³/s² and R⊕ = 6,378.135 km, so derived values
in `silver/gp_derived` use them too. Worked examples:

| Object | Mean motion | a | Period | Perigee / apogee | Speed |
| --- | --- | --- | --- | --- | --- |
| ISS | 15.50 rev/day | 6,795 km | 92.9 min | 414 / 419 km | 7.7 km/s |
| Starlink shell | 15.06 rev/day | 6,927 km | 95.6 min | 548 / 549 km | 7.6 km/s |
| Geostationary | 1.0027 rev/day | 42,165 km | 1,436 min | ~35,786 km | 3.1 km/s |

The same relation is a physics check (DQ-05): a period that disagrees with the semi-major axis
means a corrupt element set. Regimes used in this project: **LEO** perigee below 2,000 km,
**GEO** period near one sidereal day, **HEO** high eccentricity, **MEO** in between.

## SGP4: elements to positions

**SGP4** (Simplified General Perturbations 4) is the analytical propagator the elements are
fitted for. Given an element set and a time, it returns position and velocity in the **TEME**
frame (an Earth-centred inertial frame). It models Earth's oblateness, atmospheric drag
(through B\*) and, for orbits above about 225 minutes, lunar and solar effects.

Accuracy is about a kilometre near the epoch and degrades by roughly one to a few kilometres
per day as the elements age, faster in low, high-drag orbits. That is why every conjunction
carries the age of both element sets, why stale elements are excluded from screening (DQ-06),
and why results here are **analytical, never operational**. `python-sgp4`'s `SatrecArray`
propagates thousands of objects over many times in one vectorised call, which is what makes
full-catalog screening feasible on a laptop.

## Conjunctions, TCA and miss distance

A **conjunction** is a close approach between two objects. For each pair it is described by:

- **TCA** (time of closest approach): the moment their separation is smallest
- **miss distance**: the separation at TCA
- **relative speed**: how fast they pass each other; in LEO up to about 15 km/s for head-on
  crossings (two objects at 7.6 km/s in opposite directions)

Screening every pair is an all-pairs problem: 30,000 objects make about 450 million pairs. The
pipeline cuts it down in stages: find pairs that are near each other at sampled times (spatial
index), drop those that will not come close before the next sample, then compute the TCA of the
rest exactly.

**Why the sampling step matters.** Positions are sampled at a coarse step Δt. Two objects
closing at relative speed *v* can pass each other between samples, so at the nearest sample
they can be up to about *v·Δt/2* apart even if they actually collide. The search radius at the
coarse stage must therefore be at least that large, not the reported threshold:

| Coarse step Δt | Worst-case gap at 15 km/s |
| --- | --- |
| 30 s | 225 km |
| 60 s | 450 km |
| 120 s | 900 km |

A 10 km radius at 60 s steps, as first written in FR-SCR4, would miss most real encounters.
The screening uses 30 s steps and sizes the radius from the fastest objects; a straight-line
estimate of the relative motion then removes nearly all of the pairs it finds (ADR-0009).

**Satellites that steer.** SGP4 assumes that nobody fires a thruster. Within a constellation such as
Starlink the satellites constantly correct their orbits to keep their distance, so predicted
passes between two of them become less real with every hour. They are kept apart from the other
results (ADR-0011).

GP data has no uncertainty (covariance), so this project reports geometry (TCA, miss distance,
relative speed, element age), not collision probability.

## Space weather and drag

The upper atmosphere is thin but not empty; in LEO it slowly drags orbits down (**decay**).
Solar activity heats the thermosphere, which expands, raising density at a given altitude and
increasing drag. Geomagnetic storms are measured by the planetary **Kp** index (0–9; Kp ≥ 5 is a
G1 storm or stronger). In February 2022 a moderate storm raised drag enough that about 40 of 49
newly launched Starlink satellites, still in a low deployment orbit, re-entered. This project
measures that effect: decay rates of LEO objects in storm versus quiet windows (FR-AN4).

## Manoeuvres

Active satellites fire thrusters to raise, lower or re-plane their orbits. In the element
history this shows as a jump in semi-major axis or inclination that drag cannot explain
(FR-AN2). Debris cannot manoeuvre, so detected "manoeuvres" of debris are a measure of false
alarms (DQ-13).
