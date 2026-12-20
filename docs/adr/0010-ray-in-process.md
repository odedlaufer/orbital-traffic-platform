# ADR-0010: Ray starts with the screening job, not as a service

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-SCR3, FR-SCR7, BM-2, CH-4
- **Amends:** ADR-0001 (`compute` profile with a Ray head)

## Context

ADR-0001 planned a Ray head as a Compose service. The first run on the real catalog (29,868
objects, 72 hours) took 196 seconds on one core of the laptop, against a target of 30 minutes. A
run is short and happens at most every two hours.

## Decision

The screening starts a local Ray instance, uses it and stops it.

- The steps are cut into ranges of 240 (two hours); each range is one task. The catalog is put
  into the object store once. Ray repeats a task whose worker dies; killing a worker in the middle
  of a run gave the same result.
- Results do not depend on the number of workers, which a test checks. `WORKERS=1` runs without
  Ray.
- A task whose worker Ray's memory monitor kills is not run again (`RAY_task_oom_retries=0`); the
  run fails within seconds. Ray's default repeats such a task without end and ignores
  `max_retries`. A worker that dies otherwise is still run again, which a test checks.
- Ray's packaging of the project folder for remote workers is turned off: workers run on the same
  machine, and the folder holds `data/` and `.env`. Its telemetry is turned off too.

| Version | |
| --- | --- |
| Ray | 2.61.0 |
| NumPy | 2.5.5 |
| SciPy | 1.18.1 |
| python-sgp4 | 2.27 |

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Ray head in Compose | Holds memory all day for a job of a few minutes, and limits the job to the cores and memory given to Docker. Rejected for now; needed only with more than one machine. |
| `multiprocessing` | Enough for this job, but without retries of lost workers and without a path to more machines. Rejected. |

## Consequences

- The same 72 hours took 36 seconds on 14 workers of the laptop, 5.4 times faster than one core.
  The curve is in the [benchmarks](../benchmarks.md): beyond 8 workers there is little to gain.
- The `screening` flow starts it in a container after every `catalog.merged` event (FR-SCR1), with
  2 workers since 2026-12-19. With 4 workers, a catalog of 29,385 objects needed about 1.7 GB. On
  2026-12-19, with the API running too, runs with 4 workers had processes killed for lack of memory
  in Docker's 6 GB (Ray's memory monitor named in the log of one, Docker's out-of-memory mark on the
  others). They did not end and held their memory; Docker stopped answering on some ports until
  they were stopped. Ray's default, reproduced while writing the test, repeats such a task without end.
- 1 worker since 2026-12-20. That day the other services held about 3.6 GB of Docker's 5.8 GB, and
  Ray's memory monitor killed a run with 2 workers. With 1 worker the same catalog took 3.8 minutes,
  well inside the 30 of the requirements; the time limit below still applies.
- The task has a time limit of 20 minutes, after which Kestra fails it. Whether Kestra also stops
  the container is not documented; the change above makes the run itself end. Runs that Kestra
  still held afterwards: [runbook](../runbook.md).
- There is no Ray dashboard between runs. `gold/screening_runs` keeps runtime, workers and counts
  of every run (FR-SCR7) until `ops_runs` exists.
