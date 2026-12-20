# Fault tests

The PRD names five faults the platform must survive (CH-1 to CH-5). Each has tests marked
`@pytest.mark.chaos("CH-n")`; `make chaos` runs all of them, unit and integration (`make up` first),
and ends with one line per fault.

| Fault | The PRD expects | What happens | Tests |
| --- | --- | --- | --- |
| CH-1: CelesTrak refuses (403, too soon) | The flow pauses until the next cycle; no retry storm | The source is blocked: no request at all until a human runs `unblock`. Stricter than the PRD, see below | `test_celestrak.py`, `test_spacetrack.py`, `integration/test_pipeline.py` |
| CH-2: a snapshot with half the objects missing | DQ-01 blocks the merge; `main` is unchanged | Blocked; the branch is kept with its report, `main` is unchanged | `test_checks.py`, `integration/test_publish.py` |
| CH-3: an element set with eccentricity 1.2 | The row is quarantined; the merge proceeds | The row goes to `silver/gp_quarantine/physics/`, the rest is merged | `test_physics.py`, `integration/test_publish.py` |
| CH-4: a Ray worker killed during a screening | Tasks retried; the run completes; results identical | The task runs again and gives the same approaches and counts as one worker alone | `test_screening.py` |
| CH-5: the NATS consumer down for 30 minutes | Messages kept; the consumer catches up; no duplicates in QuestDB | Every row is stored once when it is back | `integration/test_space_weather_stream.py` |

## CH-1: blocked, not paused

Any refusal blocks its source until a human runs `python -m ingest.celestrak unblock <group>` or
`python -m ingest.spacetrack unblock`: for CelesTrak any answer but 200 or 304, for Space-Track 401,
403, 429, a failed login or an error inside a 200 answer. Later runs make no request and exit with
code 2. CelesTrak asks automated clients to stop at the first such answer and tell a human, and
blocks the IP address of clients that go on (`docs/data-sources.md`); waiting for the next cycle
would ask again unseen. Network failures without an answer are not refusals and may be retried.

## CH-4: and when Ray runs out of memory

A worker that dies is run again (`max_retries` 3). A worker that Ray's memory monitor kills is not:
the run fails within seconds, instead of repeating the task forever, which is Ray's default
([ADR-0010](adr/0010-ray-in-process.md)). That second test runs on Linux only, where the monitor
exists.

## CH-5: how the test stands in for 30 minutes

The test stops the consumer, sends 30 rows of one minute each and the 5 rows from before the stop
again, as SWPC's overlapping files do, then starts the consumer again under the same durable name.
It does not wait 30 real minutes; it checks that the stream keeps messages for at least that long
(it keeps them for 90 days, and drops repeated messages for 26 hours). The consumer catches up 30
rows, and QuestDB holds 35 rows with 35 different minutes.

## Results

On 2026-12-20, against a local lakeFS, NATS and QuestDB: all 21 fault tests passed.

```text
CH-1: ok (10 passed)
CH-2: ok (2 passed)
CH-3: ok (7 passed)
CH-4: ok (1 passed)
CH-5: ok (1 passed)
```
