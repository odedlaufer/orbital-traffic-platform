# Orbital Traffic & Space Weather Platform

Space situational awareness data platform built on public orbital data. It ingests the full
public satellite catalog (OMM, 6-digit-safe), versions every snapshot with lakeFS, screens
every LEO pair for close approaches 72 h ahead with Ray, validates the results against
CelesTrak SOCRATES, and links orbital decay to real-time space weather.

> **Status:** early development (Phase 0 — setup).
>
> Results are analytical only and must not be used for operational collision avoidance.

## Data use

Orbital data from [CelesTrak](https://celestrak.org) and [Space-Track.org](https://www.space-track.org);
space weather from [NOAA SWPC](https://www.swpc.noaa.gov). Raw Space-Track element sets are
never redistributed; only derived results are published.

## License

[MIT](LICENSE)
