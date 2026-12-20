# Data sources and usage policies

Policies checked on **2026-11-29** against each provider's own pages (links at the end). They
are hard requirements: every client in `ingest/` and `spaceweather/` must enforce them in code,
and Phase 1+ tests must cover the error paths. Re-check before each phase that adds a client.

## Summary

| Source | Account | We use | Our maximum rate | On error |
| --- | --- | --- | --- | --- |
| Space-Track `gp` | free | full current catalog, OMM JSON (ADR-0006) | 1 query per 2 h (limit: 1/hour, random minute) | Back off on 429; never retry in a loop |
| CelesTrak GP | none | OMM JSON per group (cross-check, fallback) | 1 download per group per update cycle (~2 h) | Stop at the first non-200; alert a human |
| CelesTrak SATCAT | none | CSV | 1 per day | Same as GP |
| CelesTrak SOCRATES | none | CSV report | at most every 12 h, on request | Same as GP |
| Space-Track | free | GP history (OMM), SATCAT | < 30 requests/min and < 300/hour, plus per-class limits below | Back off on 429; never retry in a loop |
| NOAA SWPC | none | 1-minute solar wind, Kp, alerts | 1 request per product per minute | Skip the cycle; retry next minute |
| GFZ Potsdam | none | Kp since 1932 | weekly, only if the file changed | Stop; the next weekly run tries again |
| NASA SPDF (OMNI2) | none | hourly solar wind and Dst per year | weekly, only files that changed | Same as GFZ |

## CelesTrak

**Endpoint.** `https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=json`, using only
the `celestrak.org` domain; other domains and legacy query forms get HTTP 301 and will stop
working.

**Format.** OMM keywords in JSON or CSV only. The legacy TLE format cannot hold catalog numbers
above 99999, and the 5-digit range ran out in mid-July 2026, so every new object has a 6-digit
number. The fixed-field SATCAT has the same limit; use the CSV SATCAT.

**Rate.** Each GP group updates about every 2 hours. Download each group at most once per update
cycle; earlier repeats are refused. CelesTrak is enforcing limits for the largest sets first
(Active GP, Starlink GP and SupGP) and has announced the same for SATCAT, SOCRATES, EOP and space
weather.

**Errors.** CelesTrak signals overuse and bad URLs with HTTP error codes (301, 403, 404, 50x).
Its policy is that automated clients stop at the first non-200 response and report it to a
human; on 50x, stop immediately. Clients that keep ignoring error responses get their IP
blocked at the firewall.

**SOCRATES (checked 2026-12-16).** The report is one CSV file,
`https://celestrak.org/SOCRATES/sort-minRange.csv`
([format](https://celestrak.org/SOCRATES/socrates-format.php)), with all approaches within 5 km over
seven days between active satellites and everything else. Active satellites of one fleet are left
out, like in our own results (ADR-0011). The usage policy says that a new report comes every 14 hours
or more and asks to download it once per update; `make validate-socrates` asks at most every 12
hours and keeps the reports in `data/socrates/`.

**What this means for our code.**
- One scheduler per source; a group is never requested twice inside its update cycle.
- Conditional requests with `If-Modified-Since` / `If-None-Match` when CelesTrak returns
  `Last-Modified` / `ETag`.
- Any non-200 stops that source's flow and raises an alert (FR-OR2, alert "Source refusal").
  No automatic retry for 403 or 50x; the next attempt is the next scheduled cycle, after a human
  has looked if the error repeats.
- Raw responses are stored in `bronze/` so nothing is downloaded twice for reprocessing.

**History.** CelesTrak also accepts special requests for historical GP data back to 1957
(delivered by e-mail) and points bulk constellation history to Space-Track.

## Space-Track.org

**Account.** Free account required; credentials live only in `.env` (`SPACETRACK_IDENTITY`,
`SPACETRACK_PASSWORD`, ENG-3). One account only: using several accounts to get around the
limits is forbidden.

**Global limits.** Fewer than 30 requests per minute and fewer than 300 per hour. Repeated
violations can lead to permanent suspension.

**Per-class limits (the ones we touch).**

| Class | Allowed frequency | How we use it |
| --- | --- | --- |
| `gp_history` | once per lifetime of the data | FR-CAT7 backfill of a frozen 463-object sample (ADR-0007): each object/time range once, stored before the next query, never requested again |
| `gp` | once per hour, at a random minute (not :00 or :59) | Catalog source (ADR-0006): full catalog every 2 h with `decay_date/null-val/epoch/>now-10` |
| `satcat` | once per day, after 17:00 UTC | Optional cross-check of CelesTrak SATCAT |
| `decay` | once per day | Optional, for reentry confirmation |

**Query patterns.** Combine object IDs into one comma-separated list instead of one query per
object. Filter to new or propagable data (`decay_date/null-val`, epoch windows). For very large
history pulls Space-Track points to yearly bundles, but those are TLE files and are not used here
(ADR-0002, OMM only); the API backfill is kept small instead (ADR-0007).

**Redistribution.** Space-Track grants blanket approval to redistribute basic SSA data with
citation, but its user agreement also forbids passing on data or derived analysis without
approval. We take the conservative reading: raw Space-Track records never leave the local lake;
only derived aggregates and conjunction results are published, with citation (ADR-0005). The globe
runs only on the local lake; the README shows a recording of it, pictures from which no record can be
taken.

**What this means for our code.**
- A client-side limiter that stays under both global windows.
- The backfill sends one query per minute, is resumable, and derives what to request from what is
  already on disk, so no range is downloaded twice.
- Batched ID lists per request.

## NOAA SWPC

**Endpoints (current).** SWPC replaced its real-time solar wind (RTSW) products in 2026:

| Data | Product | Window |
| --- | --- | --- |
| Solar wind plasma | `https://services.swpc.noaa.gov/json/rtsw/rtsw_wind_1m.json` | up to 1 day |
| Magnetic field | `https://services.swpc.noaa.gov/json/rtsw/rtsw_mag_1m.json` | up to 1 day |
| Planetary Kp | `https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json` | recent days |
| Alerts | `https://services.swpc.noaa.gov/products/alerts.json` | recent alerts |

The old `products/solar-wind/plasma-*.json` and `mag-*.json` files (including the 7-day ones)
were removed on or about 2026-04-30. The new files add `source` (spacecraft) and `active`
fields and rename plasma fields (`density` → `proton_density`, `speed` → `proton_speed`,
`temperature` → `proton_temperature`). Kp and several other products switched from a header-row
array layout to JSON objects with unquoted numbers on or about 2026-03-31.

**Spacecraft (checked 2026-12-15).** The solar wind files hold SOLAR-1, ACE and IMAP. SOLAR-1 is
SWPC's primary source since 2026-06-30, with ACE as the backup; DSCOVR data is no longer processed.
Times are UTC without saying so, and those of IMAP do not fall on the full minute. The files are 3 MB
and 1.7 MB, so the poller asks for compressed ones and only if they changed.

**Rate.** One request per product per minute (PRD §4).

**Licence.** NOAA data is open; we must not imply NOAA endorsement, and modified data must not
be presented as original NOAA data.

**What this means for our code.**
- The poller targets the `json/rtsw/*_1m.json` products and parses objects, not header rows.
- No 7-day files exist any more, so gap backfill (FR-SW3) can only recover the last 24 hours;
  longer gaps are covered by the hourly archive below.

## History: GFZ Potsdam and NASA OMNI2

Checked on 2026-12-15. `make space-weather-history` loads both from 2016 on (FR-SW4) and keeps the
files in `data/space_weather/`; a file is downloaded again only if it changed (`If-Modified-Since`).

| Data | File | Notes |
| --- | --- | --- |
| Kp, every 3 hours | `https://kp.gfz.de/fileadmin/files_for_gfz_cms/Kp_ap_since_1932.txt` | 4 MB, updated daily; recent values are preliminary (`D` = 0) and replaced later |
| Solar wind and Dst, hourly | `https://spdf.gsfc.nasa.gov/pub/data/omni/low_res_omni/omni2_{year}.dat` | 2.7 MB per year; a few weeks behind, older years are revised now and then |

GFZ produces the official Kp; the value from SWPC is an estimate for the last days. The PRD named
NCEI and OMNIWeb. OMNI2 already combines the spacecraft at L1 and shifts them to the Earth, so NCEI
is not needed. Hourly values are enough for storms and orbital decay, so they go to a table of their
own and are never mixed with the minutes of the live stream.

**Licence.** Kp: CC BY 4.0, cite Matzka et al. (2021), https://doi.org/10.5880/Kp.0001. The GFZ file
with sunspot numbers has a non-commercial licence, so we use the one without them. OMNI: acknowledge
NASA's Space Physics Data Facility (SPDF).

## Attribution

Published outputs (README, Evidence reports, GitHub Pages) credit CelesTrak, Space-Track.org
(18th/19th Space Defense Squadron data), NOAA SWPC, GFZ Potsdam and NASA SPDF, and state that
results are analytical, not operational.

## Sources

- CelesTrak usage policy: https://celestrak.org/usage-policy.php
- CelesTrak GP data formats and queries: https://celestrak.org/NORAD/documentation/gp-data-formats.php
- Space-Track API use guidelines and user agreement: https://www.space-track.org/documentation
- SWPC data access: https://www.spaceweather.gov/content/data-access
- SWPC solar wind data and display changes: https://swpc-drupal.woc.noaa.gov/news/solar-wind-data-and-display-changes
- GFZ Kp data and formats: https://kp.gfz.de/en/data
- OMNI2 format: https://spdf.gsfc.nasa.gov/pub/data/omni/low_res_omni/omni2.text
- SWPC format change notice SCN 26-21: https://www.weather.gov/media/notification/pdf_2026/scn26-21_Data_Format_Changes_Impacting_SWPC_Products.pdf
- NOAA open data licence (NODD): https://registry.opendata.aws/noaa-space-weather
