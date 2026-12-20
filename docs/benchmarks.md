# Screening benchmarks

Measured on 2026-12-15 with `make benchmark` on an Apple M4 Pro (14 cores), for the real catalog of
that day: 29,877 objects in low Earth orbit, 72 hours ahead in 30-second steps. The raw numbers are
in [`reports/data/benchmarks.csv`](../reports/data/benchmarks.csv). Every variant of BM-2 and BM-3
gave exactly the same approaches.

## BM-1: finding the pairs worth checking

Comparing every pair at every step would take **53 hours** on one core. The k-d tree does it in
**2.5 minutes**, 1,276 times faster, and missed none of the candidates in the steps where both ran.

| Method | One core | Pairs compared | Faster |
| --- | --- | --- | --- |
| All pairs | 52.8 h | 3,856 billion | 1 x |
| Only pairs whose altitude ranges overlap | 23.2 h | 1,102 billion | 2.3 x |
| Altitude ranges and k-d tree | 143 s | 453 million | 1,327 x |
| **k-d tree (used)** | 149 s | 855 million | 1,276 x |

Times are scaled from 2 steps (the first two rows) or 60 steps (the others) to all 8,641, and leave
out the propagation and the final refinement, which are the same for all four. The altitude filter
saves 4% on top of the tree. That is not worth a margin that has to be right, so it is not used
(ADR-0009).

## BM-2: workers

![Speed-up by number of workers: 206 s with 1, 106 s with 2, 57 s with 4, 39 s with 8 and 36 s with 14 workers](images/screening-speed-up.svg)

| Workers | Runtime | Faster | Memory of the largest worker |
| --- | --- | --- | --- |
| 1 | 206 s | 1.0 x | - |
| 2 | 106 s | 1.9 x | 608 MB |
| 4 | 57 s | 3.6 x | 592 MB |
| 8 | 39 s | 5.3 x | 592 MB |
| 14 | 36 s | 5.7 x | 535 MB |

Up to 4 workers the result is close to perfect: about 7 seconds, such as starting Ray and merging
the results, do not get shorter. Beyond that the cores slow each other down, and only 10 of the 14
are fast ones. The automatic runs use 1 worker, 206 seconds here: with 2 and 4, Ray ran out of memory in
Docker next to the other services ([ADR-0010](adr/0010-ray-in-process.md)). The target in the
requirements was 30 minutes.

## BM-3: size of a Ray task

| Hours per task | Tasks | Runtime |
| --- | --- | --- |
| 1 | 73 | 37 s |
| **2 (used)** | 37 | 36 s |
| 6 | 13 | 35 s |
| 24 | 4 | 74 s |

Between 1 and 6 hours it makes no difference. With 24 hours there are only three full tasks and a
last one of a single step, so most cores have nothing to do. Shorter tasks lose less work when a
worker dies.

## BM-5: size of the catalog

12 hours on one core, for random samples of the catalog.

| Objects | Runtime | Pairs from the tree |
| --- | --- | --- |
| 5,000 | 3.5 s | 3.7 million |
| 10,000 | 8.1 s | 15.3 million |
| 20,000 | 19.4 s | 63.1 million |
| 29,877 | 32.9 s | 142.5 million |

Six times as many objects take nine times as long. Comparing all pairs would take 36 times as long.

## BM-4: step size

The comparison with [SOCRATES](validation.md) for three step sizes, 72 hours on 4 workers, measured on
2026-12-17 with `make benchmark-step-size`. The raw numbers are in
[`reports/data/step_sizes.csv`](../reports/data/step_sizes.csv).

| Step | SOCRATES events found | Runtime | Pairs from the tree | Memory of the largest worker |
| --- | --- | --- | --- | --- |
| **30 s (used)** | 70,201 of 70,201 | 56.9 s | 859 million | 658 MB |
| 60 s | 70,201 of 70,201 | 67.5 s | 2,436 million | 949 MB |
| 120 s | 70,201 of 70,201 | 116.1 s | 6,188 million | 1,689 MB |

A longer step needs fewer positions but a wider search, so it has more pairs to check. All three find
every event ([ADR-0004](adr/0004-screening-parameters.md)).

The comparison earlier that day had 70,202 events. In between, newer data had changed the element sets
of 142 objects in the lake, and one event could no longer be compared with the same ones.

## Globe

On 2026-12-20, in Chrome on the laptop with CesiumJS from jsDelivr, the globe was ready 1.5 s after it
was asked for: the catalog of 00:01 UTC, 32,725 objects. The page measures this itself and shows it.
The PRD asks for less than 3 s ([ADR-0016](adr/0016-globe-propagator.md)).

## API latency

200 requests per endpoint with varied parameters, one after the other, on 2026-12-18 with
`make api-latency`: the catalog of 08:20 UTC, 32,715 objects. The raw numbers are in
[`reports/data/api_latency.csv`](../reports/data/api_latency.csv). The PRD asks for less than 300 ms.

| Endpoint | p50 | p95 | Slowest |
| --- | --- | --- | --- |
| `/objects/{id}` | 1.1 ms | 1.2 ms | 1.4 ms |
| `/objects/{id}/position` | 1.8 ms | 2.6 ms | 3.2 ms |
| `/conjunctions`, a time window | 2.8 ms | 3.5 ms | 4.6 ms |
| `/conjunctions`, one object | 1.9 ms | 2.6 ms | 3.6 ms |
| `/population` | 1.1 ms | 1.6 ms | 2.3 ms |
| `/space-weather/latest` | 2.8 ms | 3.8 ms | 12.6 ms |

Everything but the space weather is answered from memory ([ADR-0015](adr/0015-api.md)). The space
weather makes four queries to QuestDB on one kept connection. With a new connection for each query it
took 200 ms (p95) on the test lake of ADR-0015.
