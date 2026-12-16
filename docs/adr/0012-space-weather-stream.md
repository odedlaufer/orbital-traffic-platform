# ADR-0012: Space weather stream: two small services, one message per row

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-SW1, FR-SW2, DQ-12, CH-5
- **Amends:** PRD §5 (QuestDB table `solar_wind`)

## Context

NOAA SWPC publishes solar wind, Kp and alerts as JSON files. The two solar wind files are rewritten
every minute, hold the last 24 hours of three spacecraft at L1 (SOLAR-1, ACE and IMAP) and are 3 MB
and 1.7 MB before compression. Values are corrected later, and SWPC can change which spacecraft it
marks as `active`. The 7-day files that the PRD relied on no longer exist.

## Decision

- A **poller** and a **consumer** run as Compose services from the pipeline image. The poller reads
  each file once a minute, checks the rows (DQ-12) and publishes the new and the corrected ones to
  NATS. The consumer writes them to QuestDB and only then acknowledges them.
- **One message per row**, on `sw.solar_wind.plasma`, `sw.solar_wind.mag`, `sw.kp` and `sw.alerts`.
  Rejected rows go to `dlq.sw.*` with the reason.
- **All spacecraft are stored**, with the `active` flag. A gap in one can be filled from another.
- **Two tables** for the solar wind, `solar_wind_plasma` and `solar_wind_mag`. An upsert in QuestDB
  replaces a whole row, so in a common table the second half to arrive would erase the first.
- Every table is upserted on time and origin, so a message may be delivered twice without harm.
- A row holds `published_at` (when SWPC wrote the file) and `stored_at`. The difference is the
  latency that the PRD limits to 2 minutes.

| Component | Version |
| --- | --- |
| QuestDB | 10.3.0 |
| questdb (Python client) | 6.1 |

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Kestra flow every minute | Starts 1,440 containers a day for a job of a second, and cannot remember the previous file. Rejected. |
| Poller writes to QuestDB directly | Simpler, but rows are lost while QuestDB is down unless the poller keeps them, and alerts on storms need the events. Rejected. |
| Only the active spacecraft | A third of the data, but no way to fill its gaps. Rejected. |

## Consequences

- After an interruption of up to 24 hours, for example while the laptop sleeps, the next file brings
  everything that was missed. Longer gaps stay open in the minutes; the hourly archive covers them.
- When the poller restarts it sends the last 24 hours again, about 8,600 rows. Storing them changes
  nothing but `stored_at`.
- QuestDB has no login and is reachable only from this computer, like NATS.
