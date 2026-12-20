# Architecture Decision Records

Each significant, hard-to-reverse decision is recorded as an ADR: the context, the decision,
the alternatives considered and the consequences. ADRs are immutable once accepted; a change
of direction is a new ADR that supersedes the old one.

File name: `NNNN-short-title.md`. Status: `Proposed`, `Accepted`, `Superseded by ADR-NNNN`.

| ADR | Title | Status |
| --- | --- | --- |
| [0001](0001-stack.md) | Platform stack | Accepted |
| [0002](0002-omm-only.md) | OMM only, never TLE; catalog numbers as 64-bit integers | Accepted |
| [0003](0003-write-audit-publish.md) | Write-audit-publish via lakeFS branches and merges | Accepted |
| [0004](0004-screening-parameters.md) | Screening parameters: 30 s steps and 5 km, confirmed with SOCRATES | Accepted |
| [0005](0005-publish-derived-results-only.md) | Publish only derived results, never raw Space-Track data | Accepted |
| [0006](0006-catalog-source.md) | Space-Track `gp` as the catalog source | Accepted |
| [0007](0007-gp-history.md) | GP history: a frozen sample of 463 objects | Accepted |
| [0008](0008-static-reports.md) | Quarto instead of Evidence for the reports | Accepted |
| [0009](0009-screening-method.md) | Screening method: 30 s steps, speed-sized search | Accepted |
| [0010](0010-ray-in-process.md) | Ray starts with the screening job, not as a service | Accepted |
| [0011](0011-passes-within-a-constellation.md) | Passes within a constellation are reported separately | Accepted |
| [0012](0012-space-weather-stream.md) | Space weather stream: two small services, one message per row | Accepted |
| [0013](0013-storm-impact-method.md) | Measuring how storms pull objects down | Accepted |
| [0014](0014-manoeuvre-detection.md) | Finding manoeuvres, with debris as the test | Accepted |
| [0015](0015-api.md) | The API answers from one lakeFS commit held in memory | Accepted |
| [0016](0016-globe-propagator.md) | The globe computes positions in the browser, in Rust compiled to WebAssembly | Accepted |
| [0017](0017-local-alerts.md) | Alerts stay on the laptop | Accepted |
