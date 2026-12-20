# Orbital Traffic & Space Weather Platform

[![ci](https://github.com/odedlaufer/orbital-traffic-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/odedlaufer/orbital-traffic-platform/actions/workflows/ci.yml)

More than 32,000 tracked objects orbit the Earth, and over half of the working satellites belong to
one company. This platform downloads the full public catalog every two hours, checks it, versions it
like code, and predicts every close approach in low Earth orbit for the next 72 hours, on one laptop.

> Results are analytical only and must not be used for operational collision avoidance.

![The 3D globe: 32,725 objects coloured by type, close approaches under 1 km as rings where two objects meet](docs/images/globe.webp)

*The local [globe](#globe) with the catalog of 2026-12-20, from 09:00 UTC, 12 seconds of orbit per
frame; recorded frame by frame in headless Chrome.*

## Results

From the catalog of 2026-12-15 and the history since December 2024:

- **Found all 70,202 close approaches that the public reference lists for the same orbit data.** That
  reference is CelesTrak's SOCRATES, computed with other software. Distances typically differ by 0.3 m
  and times by 0.3 ms ([comparison](docs/validation.md)).
- **Every pair of 29,877 objects screened 72 hours ahead in 36 seconds.** Comparing all pairs at every
  step would take 53 hours on one core ([benchmarks](docs/benchmarks.md)).
- **Public orbits cannot reliably predict passes between two Starlinks.** They steer to keep their
  distance, and the orbit model does not know it: their predicted passes grow from 11,792 to 40,334 per
  12 hours over the three days. Passes within a constellation are therefore reported separately
  ([ADR-0011](docs/adr/0011-passes-within-a-constellation.md)).
- **90,164 other passes within 5 km, 3,565 of them within 1 km.** That is 4.0%, the share expected if
  objects pass each other at random, and it stays level over the three days.
- **16,952 working satellites, two thirds of them Starlinks.** 1,660 objects already have a 6-digit
  catalog number, which the old TLE format cannot hold; this platform never uses TLE.
- **A 3D globe of all 32,725 objects is ready in 1.5 s.** Positions are computed in the browser by
  SGP4 in Rust compiled to WebAssembly and match the API's to within a metre; the target was 3 s
  ([ADR-0016](docs/adr/0016-globe-propagator.md)).
- **An API answers in under 4 ms.** Objects, positions, close approaches, population and space weather
  for 32,715 objects, measured on 2026-12-18 at the 95th percentile on the laptop; the target was 300 ms
  ([ADR-0015](docs/adr/0015-api.md)).
- **Strong solar storms make debris sink up to 1.5 times as fast.** From 86 storms in two years of orbits,
  each object compared with itself on calm days: 1.48 times as fast at 600 to 700 km in the first three
  days of a strong storm (95% range 1.14 to 1.74), and no measurable effect in minor storms. The same
  calculation on calm days gives 1.03 ([ADR-0013](docs/adr/0013-storm-impact-method.md)).

![Debris at 700 to 800 km sinks fastest on the first day of a strong storm and is back to normal within days](docs/images/storm-response.svg)

## How it works

```mermaid
flowchart LR
    ST[Space-Track<br>catalog, every 2 h] --> B
    CT[CelesTrak<br>SATCAT, daily] --> B
    subgraph lake [lakeFS on SeaweedFS]
        B[ingest branch] --> C{checks}
        C -- pass --> M[main]
        C -- fail --> K[branch is kept,<br>main unchanged]
        S[screening branch] --> D{checks}
        D -- pass --> M
    end
    M -- catalog.merged on NATS --> R[screening<br>Ray, k-d tree, SGP4]
    R --> S
    M --> P[population analytics<br>DuckDB] --> Q[report<br>Quarto]
    SW[NOAA SWPC<br>solar wind, Kp, alerts, every minute] --> N[NATS] --> DB[QuestDB]
```

1. **Ingest.** Kestra downloads the catalog within the limits of the sources and writes it to its own
   lakeFS branch.
2. **Check and publish.** Great Expectations and orbit physics checks decide whether the branch is
   merged. Readers of `main` never see an unchecked or half-written catalog.
3. **Screen.** The merge sends an event that starts the screening. Positions come from SGP4, a k-d tree
   finds pairs that could meet, and SGP4 gives the exact moment and distance of each closest approach.
   The result is checked and merged the same way.
4. **Analyse.** DuckDB models describe who and what is in orbit; the report is built from them.
5. **Watch space weather.** Two small services bring solar wind, geomagnetic activity and alerts into
   QuestDB every minute. Rows wait in NATS while the database is down, and corrections replace the
   earlier value.

How the screening was tested: a [comparison with SOCRATES](docs/validation.md), constructed encounters
with a known time and distance, a second-by-second search of 30 minutes of a made-up catalog that found
the same 3,986 approaches, SGP4 positions compared with Skyfield, and a worker killed in the middle of a
run without changing the result.

## Status

| Part | State |
| --- | --- |
| Catalog ingestion, checks, versioning | Done, runs every 2 hours |
| Two years of orbit history for 463 objects | Done |
| Population analytics and report | Done |
| Conjunction screening and benchmarks | Done, runs after every new catalog |
| Live space weather, and its history since 2016 | Done, runs every minute |
| Effect of solar storms on orbits | Done |
| Manoeuvre detection | Done |
| Validation against CelesTrak SOCRATES | Done |
| API | Done |
| 3D globe | Done, local |
| Alerts | Done, local |
| SLO report (`make demo`) | Done |
| Continuous integration | Done, every pull request |

## Run it

Needs Docker, [uv](https://docs.astral.sh/uv/) and a free
[Space-Track account](https://www.space-track.org/auth/createAccount). The services use about 3.3 GB of
memory. Docker Desktop may take half of the computer's memory and keep it, so limit it to 6 GB in
Settings, Resources.

```bash
make setup                      # locked Python environment
make env                        # .env with random local secrets
```

Add `SPACETRACK_IDENTITY` and `SPACETRACK_PASSWORD` to `.env`, then:

```bash
make up                         # start the platform
make pipeline SOURCE=satcat     # object names, types and owners
make pipeline                   # the catalog: ingest, check, merge
make screen                     # close approaches for the next 72 hours
make validate-socrates          # compare them with the newest SOCRATES report
make space-weather-history      # Kp and hourly solar wind since 2016
make space-weather              # current solar wind, Kp, alerts and gaps
make report-preview             # population report in the browser
make demo                       # the SLOs of the PRD, measured now
```

After that Kestra keeps everything up to date; its UI is on <http://localhost:8080>. `make alerts`
shows what needs attention ([ADR-0017](docs/adr/0017-local-alerts.md)). `make help` lists
all commands, `make check` runs the linters, strict type checks and unit tests.

`make demo` measures the service levels of the PRD on the running platform: catalog freshness,
completeness, 6-digit coverage, physics checks, screening runtime, SOCRATES recall and miss distance,
space weather delay and completeness, and API latency. Each line names its source, and a source
with nothing in it yet is shown as not measured rather than passed. The globe measures its own
load time in the browser.

## API

`make up` also starts the API on <http://localhost:8081>, with its documentation on
<http://localhost:8081/docs>. It reads the newest version of the lake and switches within a minute when
a pipeline merges.

```bash
curl localhost:8081/objects/25544                          # the ISS: SATCAT entry and orbit
curl localhost:8081/objects/25544/position                 # where it is now
curl "localhost:8081/conjunctions?object=25544&max_km=2"   # its close approaches
curl localhost:8081/population
curl localhost:8081/space-weather/latest
```

## Globe

`make globe` opens <http://localhost:8081/globe>: every object of the newest catalog on a 3D globe,
coloured by type, with a time slider over the 72 hours of the screening. Close approaches under 1 km
show around their time of closest approach as a ring where the two objects meet and a line from each.
Click an object for its details.

The positions are computed in the browser by SGP4 in Rust, compiled to WebAssembly on GitHub
([ADR-0016](docs/adr/0016-globe-propagator.md)); they match the API's to within a metre. CesiumJS
comes from a public CDN with the imagery it ships, so no account is needed. The globe runs on the
local lake and is not published.

## Documentation

- [Orbital primer](docs/orbital-primer.md): orbits, SGP4 and close approaches for software people
- [Decisions](docs/adr/README.md): what was chosen, what was rejected, and why
- [Comparison with SOCRATES](docs/validation.md)
- [Benchmarks](docs/benchmarks.md)
- [Data sources](docs/data-sources.md): rate limits and how the code keeps them
- [Runbook](docs/runbook.md): what to do when something goes wrong
- [Fault tests](docs/fault-tests.md): the five faults of the PRD and how the platform handles them

## Data use

Orbital data from [CelesTrak](https://celestrak.org) and [Space-Track.org](https://www.space-track.org),
space weather from [NOAA SWPC](https://www.swpc.noaa.gov), the Kp index from
[GFZ Potsdam](https://kp.gfz.de) ([Matzka et al. 2021](https://doi.org/10.5880/Kp.0001), CC BY 4.0) and
hourly solar wind from [NASA SPDF](https://omniweb.gsfc.nasa.gov) (OMNI2).
Raw Space-Track element sets are never redistributed; only derived results are published.

## License

[MIT](LICENSE)
