# ADR-0016: The globe computes positions in the browser, in Rust compiled to WebAssembly

- **Status:** Accepted
- **Date:** 2026-12-19
- **Requirements:** FR-VIS1, globe load time < 3 s

## Context

The globe (FR-VIS1) shows every object of the catalog, more than 32,000, moving with a time slider.
Asking the API for positions on every frame means one request per frame for the whole catalog.
Computing them in the browser needs only the element sets, once per commit, and the same answer as
the API, which uses python-sgp4 and Skyfield (ADR-0015).

Two limits: nothing may cost money, and nothing may be installed or stored on the laptop that runs
the platform. Raw Space-Track records never leave the local lake (`docs/data-sources.md`), so the
globe runs locally against the local API and is not published with its data.

## Decision

- **Positions are computed in the browser** by a small Rust library, `globe/propagate`, compiled to
  WebAssembly. It uses the crate `sgp4` 2.4.0 with the constants of python-sgp4: WGS72, and the
  sidereal time of the IAU convention. Positions are in TEME and in the Earth-fixed frame, which takes
  UT1 − UTC from the API.
- **It must give the positions of the API.** `make globe-fixture` writes the positions of python-sgp4
  (TEME) and Skyfield (Earth-fixed) for 280 objects of seven kinds (low, sun-synchronous, decaying,
  GPS, geostationary, Molniya, transfer) at eight times from a day before the epoch to just over 14 days after,
  and which positions the API refuses. The Rust tests and the WebAssembly build must agree within
  1 cm and refuse the same positions.
- **Both refuse the same positions:** more than 14 days from the epoch, an SGP4 error, below the
  surface (6378.135 km), escape speed, and from the hour on which the object came down.
- **When an object came down is decided once per commit by the API**, and sent with the element sets
  (`GET /globe/catalog`). It is the first whole UTC hour in the 14 days after the epoch at which SGP4
  fails or the perigee of the osculating orbit is below the surface.
- **The WebAssembly is built and tested on GitHub** (`.github/workflows/globe.yml`, free for a public
  repository), against the same reference in Node. Neither Rust nor its build output is needed on the
  laptop. After a merge to `main` that changes it, the checked build is published as a release,
  `propagate-<commit>`, with the SHA-256 of its two files; the API image downloads one pinned release
  and checks those sums.
- **CesiumJS draws the globe** (the next pull request).

## Deviations from the PRD

| PRD | Here | Why |
| --- | --- | --- |
| CesiumJS globe | CesiumJS globe, positions from Rust in WebAssembly | One request per commit instead of one per frame. |
| Q5: static GitHub Pages globe or hosted API | Local only; a recording goes in the README | Raw Space-Track records are not published. |

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Positions from the API on every frame | 32,000 positions per request, many per second, through Python. Rejected. |
| satellite.js in the browser | Another SGP4 to compare with python-sgp4; no gain over the Rust crate, which could be checked here first. Rejected. |
| Decide in the browser when an object came down | Scanning every object hour by hour made the first frame take 1,634 ms natively. Rejected. |
| Came down where the radius is below the surface on a whole hour | Missed transfer orbits that dip below for 6 to 10 minutes per revolution, up to 11.5 days late. Rejected. |

## Consequences

- Measured when written: the Rust positions differ from those of python-sgp4 and Skyfield by at most
  1.9 mm, and by 9.1 mm for a decaying object shortly before it comes down.
- Without the rule for coming down, the two SGP4 implementations give different positions, none of
  them real, after an object has come down. The crate also gives positions below the surface where
  python-sgp4 returns error 6.
- Of the 280 objects, the 54 that go below the surface within 14 days are found down at most 58
  minutes after they first do (checked every minute); none of the other 226 is.
- On a lake of full size, measured on two cores: loading a commit takes 6.5 s instead of 0.21 s, most
  of it for when objects came down; the API takes 683 MB after the first load and between 738 and
  758 MB while it loaded six new commits in a row, 780 MB at most. `/globe/catalog` is 2.9 MB, 0.94 MB
  compressed, and takes 0.14 to 0.2 s once per commit.
- The screening does not use the rule for coming down yet.
