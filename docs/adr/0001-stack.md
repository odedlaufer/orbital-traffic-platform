# ADR-0001: Platform stack

- **Status:** Accepted
- **Date:** 2026-11-29
- **Requirements:** PRD §2 (stack decision), §4 (constraints), ENG-2 (pinned versions)

## Context

The platform ingests the public orbital catalog several times a day, versions every snapshot,
screens all LEO pairs for close approaches, streams space weather and serves the results. It
runs on one laptop (about 16 GB RAM, 8 cores) with Docker Compose, and no paid or cloud
services. As a portfolio project it should use a layer for each concern that differs from my
previous projects (Databricks, Spark, Flink, Delta, Iceberg, Kafka, Airflow, Dagster, Grafana),
while every choice still has to be the right tool for its job.

## Decision

| Layer | Choice | Why |
| --- | --- | --- |
| Language and packaging | Python 3.12, uv (lockfile), ruff, mypy strict | One toolchain; reproducible installs |
| Object storage | **SeaweedFS** (S3 API) | Maintained, Apache-2.0 S3 store; see "Deviation from the PRD" |
| Data versioning | lakeFS, PostgreSQL as its metadata store | Git-like branches and merges for write-audit-publish (PRD §6.2) |
| Lake format | Parquet, GeoParquet | Portable; versioning is lakeFS's job, not the table format's |
| Parallel compute | Ray (Core + Data) | Python-native distributed numerics for vectorised SGP4 |
| Orbital maths | python-sgp4 (`SatrecArray`), Skyfield, NumPy, SciPy `cKDTree` | Standard propagator; fast spatial index for pair screening |
| Streaming | NATS JetStream | Light broker with persistence and replay |
| Time series | QuestDB | `SAMPLE BY`, `ASOF JOIN`, fast ingest of 1-minute solar wind |
| Query engine | DuckDB (spatial) | In-process SQL over Parquet |
| Orchestration | Kestra | Declarative YAML flows, event triggers, UI |
| Data quality | Great Expectations Core + physics validators | Generic checks plus orbit-physics checks |
| Serving | FastAPI | Typed API for objects, positions and conjunctions |
| Visualisation | CesiumJS globe, Evidence reports | 3D globe; BI as code, versioned in Git |
| CI | GitHub Actions | Same pipeline locally (pre-commit, make) and in CI |

### Deviation from the PRD: SeaweedFS instead of MinIO

The PRD lists MinIO as object storage. MinIO's community edition stopped publishing Docker
images and binaries in October 2025, and the upstream repository was archived in 2026; the
community server no longer receives fixes. Building a new platform on it would mean owning an
unmaintained storage layer.

Alternatives considered:

| Option | Licence | Assessment |
| --- | --- | --- |
| **SeaweedFS** | Apache-2.0 | Mature, actively released, single container for a dev setup, S3 API that lakeFS supports. **Chosen.** |
| Garage | AGPL-3.0 | Stable, but the cluster layout must be assigned by hand after start; extra bootstrap for no gain here. |
| RustFS | Apache-2.0 | Closest MinIO drop-in, but young; not yet a safe default. |
| Ceph RGW | LGPL | Built for large clusters; far too heavy for a laptop. |
| MinIO from an archived image | AGPL-3.0 | Frozen and unpatched. |

lakeFS only needs an S3-compatible endpoint, so the choice is isolated behind the
`LAKEFS_BLOCKSTORE_S3_*` settings; swapping the store later changes configuration, not code.

### Services are added when first used

The PRD's Phase 0 lists every service in Compose up front. Instead, each service joins Compose
in the phase whose code first uses it, so nothing runs as an idle placeholder and every service
in the file is exercised by a test.

| Compose profile | Services | Added in |
| --- | --- | --- |
| `lake` | SeaweedFS, PostgreSQL, lakeFS | Phase 0 |
| `stream` | NATS JetStream, QuestDB | Phase 1 (`catalog.merged`, `ops_runs`) |
| orchestration | Kestra | Phase 1 (`ingest_gp` flow) |
| `compute` | Ray head | Phase 3 |
| `serve` | FastAPI | Phase 6 |

## Pinned versions (ENG-2)

Container images are pinned by tag and digest in `docker-compose.yml`; Python packages by
`uv.lock`. This table records versions as each component is introduced.

| Component | Version | Since |
| --- | --- | --- |
| Python | 3.12 | Phase 0 |
| SeaweedFS | 4.55 | Phase 0 |
| PostgreSQL | 18.7 (alpine 3.24) | Phase 0 |
| lakeFS server | 1.88.0 | Phase 0 |
| lakeFS Python SDK | lakefs 0.17 / lakefs-sdk 1.88 | Phase 0 |
| PyArrow | 26.0 | Phase 0 |
| Ray, NumPy, SciPy, python-sgp4 | recorded in ADR-0010 | Phase 3 |
| QuestDB | recorded in ADR-0012 | Phase 4 |

## Consequences

- One S3 store, one lakeFS, one Postgres: `make up` gives a working lake in under a minute.
- lakeFS's local KV store is for testing only, so PostgreSQL is part of the stack from day one.
- Clients reach objects through the lakeFS API with pre-signed URLs disabled, because the store's
  in-cluster hostname is not reachable from the host.
- The stack is broad; every layer must stay justified by a requirement, and each service
  arrives with the code and tests that use it.
