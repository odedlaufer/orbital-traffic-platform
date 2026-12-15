# ADR-0008: Quarto instead of Evidence for the reports

- **Status:** Accepted
- **Date:** 2026-12-15
- **Requirements:** FR-VIS2, open question Q5, PRD §4 (no paid services or cloud deployment)
- **Amends:** ADR-0001 (visualisation layer)

## Context

ADR-0001 chose Evidence for BI as code: SQL and Markdown in Git, built into static pages for
GitHub Pages. Evidence changed in 2026. The version that builds static sites (npm, 40.1.8) had its
last release in February 2026 and its project template marks it as deprecated. Its successor,
Evidence Core, has no build step: `evidence serve` runs queries on page load against a warehouse or
a Postgres or ClickHouse server, and cannot read local files.

## Decision

The reports are Quarto pages in `reports/`, with Altair charts, rendered to static HTML.

- `make report-data` exports the newest gold tables to `reports/data/*.csv`. The files are small,
  hold counts only (ADR-0005) and are committed, so a fresh clone builds the reports without the
  lake, and Git shows how the published numbers changed.
- `make report` renders the site. The tools are a separate `reports` dependency group and are not
  part of the pipeline image.
- `make report-publish` pushes the built site to the `gh-pages` branch from the laptop. It refuses
  uncommitted changes in `reports/`, so the public page always matches a commit.
- SQL stays in `analytics/sql/`; the pages read finished tables and do not define metrics.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Evidence 40.1.8 | Works and matches the PRD, but a new project on a deprecated version. Rejected. |
| Evidence Core | Maintained, but needs a running server and a copy of the gold tables in Postgres, and cannot be published as static pages. Rejected. |
| Observable Framework | Static and good for maps, but one release in the last year, and charts in a second language. Rejected. |
| **Quarto** | Actively released, static output, Python like the rest of the project, installed with uv. **Chosen.** |

## Consequences

- One language and one lockfile for the pipeline and the reports.
- The pages have no server: filters must work in the browser, and fresh numbers need a new build.
