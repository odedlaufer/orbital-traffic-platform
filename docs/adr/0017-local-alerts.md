# ADR-0017: Alerts stay on the laptop

- **Status:** Accepted
- **Date:** 2026-12-20
- **Requirements:** PRD 7.4, FR-OR3, FR-WAP3
- **Amends:** FR-OR3 (alerts to Slack), ENG-3 (Slack webhook in `.env`)

## Context

The PRD lists six alerts and sends them to Slack. Slack needs a workspace and a webhook, and its
messages leave the laptop. On 2026-12-19, screenings that had run out of memory held Docker's memory
for hours, and nothing said so until commands stopped answering (runbook).

## Decision

Alerts are checked and kept on the laptop; nothing is sent anywhere.

- **Kestra runs `python -m alerts.check` every 5 minutes** (flow `alerts`), in the pipeline image like
  the other jobs.
- **The six alerts of the PRD**, each from data the platform already has:

  | Alert | Holds when | Read from |
  | --- | --- | --- |
  | Catalog stale | No Space-Track catalog merged into `main` for 6 hours | lakeFS: merge commits on `main` |
  | Merge blocked | An ingest branch is kept because a blocking check failed | lakeFS: `ingest-*` branches whose last audit did not pass and that differ from `main` |
  | Screening slow | The last screening took more than 30 minutes, or started that long ago and has not ended | `data/state/screening.json`, written by the screening when it starts and ends |
  | Source refusal | A source is blocked after a refusal | `data/state/celestrak.json`, `spacetrack.json`, `spacetrack-history.json` |
  | Space weather gap | No new solar wind row for 10 minutes | QuestDB |
  | Storm | Kp of 5 or more (informational) | QuestDB |

  One more since 2026-12-20, because screenings that Kestra held in QUEUED never started, so
  "Screening slow" never saw them ([runbook](../runbook.md)):

  | Alert | Holds when | Read from |
  | --- | --- | --- |
  | Catalog not screened | The newest merged catalog has no screening 45 minutes after its merge | lakeFS: newest catalog snapshot on `main` and `gold/screening_runs` |

- **A source that cannot be read is an alert too** ("Check failed"), so that a lake that is down does
  not look like a quiet one.
- **An alert opens when it first holds and clears when it no longer does.** Open alerts and the last
  500 openings and clearings are kept in `data/state/alerts.json`.
- **`make alerts`** prints them, and the API serves them at `/alerts`.

## Alternatives considered

| Option | Assessment |
| --- | --- |
| Slack, as in the PRD | Needs a workspace and a webhook; messages leave the laptop. Not chosen. |
| ntfy.sh push to a phone | No account, but anyone who guesses the topic can read it. Not chosen. |
| Ask Kestra which screenings run too long | Its search API's filters and result fields could not be confirmed for 2.0.13; the screening's own start and end are simpler and need no Kestra. |
| Kestra's own failure notifications | Kestra knows that a task failed, not that a catalog is stale or the solar wind stopped. |

## Consequences

- Nobody is told: an alert is seen when someone runs `make alerts` or asks `/alerts`.
- A screening that is killed leaves its start in `screening.json`; its alert stays open until the next
  screening starts.
- Sending them later means one more step after `update`; the checks and the log stay as they are.
