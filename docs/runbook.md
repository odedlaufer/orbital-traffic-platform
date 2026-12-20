# Runbook

What to do when something goes wrong, from what was seen on this laptop. Run the commands from the
repository folder.

Start with `make alerts`: Kestra checks every 5 minutes for a stale catalog, blocked merges, a slow
or unfinished screening, blocked sources, gaps in the solar wind and storms
([ADR-0017](adr/0017-local-alerts.md)).

## A screening hangs, or keeps coming back

**Seen on 2026-12-19.** Screenings ran out of memory in Docker and did not end (fixed since:
ADR-0010). Kestra still held two of those runs as RUNNING. Whenever their container stopped or
Kestra restarted, Kestra handed their task out again, with the flow as it was when the run began
(4 workers), and it ran out of memory again. While such a run held its memory, Docker stopped
answering on some ports (8000, 8333, 9000, and 8080 for Kestra).

Kestra keeps a record of every task it gives to a worker and removes it only when the worker
reports a result; when a worker is lost, it resubmits the task
([Kestra: worker job resubmission](https://kestra.io/docs/administrator-guide/servers)).

**Signs**

- A container with a random name (Kestra's screening task) running for more than a few minutes:

  ```sh
  docker ps --format '{{.Names}} {{.Status}}' | grep -v '^orbital-traffic-platform-'
  ```

- Screening runs that Kestra holds as RUNNING or KILLING:

  ```sh
  docker exec -i orbital-traffic-platform-kestra-postgres-1 psql -U kestra -d kestra -c "SELECT id, state_current, value->>'flowRevision' AS rev, start_date FROM executions WHERE namespace = 'orbits' AND flow_id = 'screening' AND NOT deleted AND state_current IN ('RUNNING', 'KILLING') ORDER BY start_date"
  ```

**What worked**

1. Stop the screening containers; the ports answer again within seconds:

   ```sh
   c=$(docker ps --format "{{.Names}}" | grep -v "^orbital-traffic-platform-"); [ -n "$c" ] && docker stop -t 10 $(echo $c)
   ```

2. Delete the runs that Kestra holds as RUNNING or KILLING, through its API. When checked right
   after, no task of theirs had come back.

   ```sh
   ids=$(docker exec -i orbital-traffic-platform-kestra-postgres-1 psql -U kestra -d kestra -At -c "SELECT id FROM executions WHERE namespace = 'orbits' AND flow_id = 'screening' AND NOT deleted AND state_current IN ('RUNNING', 'KILLING')")
   [ -n "$ids" ] && uv run --frozen python - $(echo $ids) <<'PY'
   import sys
   import httpx
   env = dict(l.split("=", 1) for l in open(".env").read().splitlines() if "=" in l and not l.startswith("#"))
   auth = (env["KESTRA_ADMIN_USER"], env["KESTRA_ADMIN_PASSWORD"])
   for run in sys.argv[1:]:
       r = httpx.delete(f"http://127.0.0.1:8080/api/v1/main/executions/{run}", auth=auth, timeout=30)
       print(run, r.status_code, r.text[:200])
   r = httpx.put("http://127.0.0.1:8080/api/v1/main/concurrency-limit", json={"namespace": "orbits", "flowId": "screening", "running": 0}, auth=auth, timeout=30)
   print("concurrency", r.status_code, r.text[:200])
   PY
   ```

   Each run answers 204, and the counter 200. The password is read from `.env` and never appears
   on the command line. The counter matters: a deleted run keeps its place in the flow's
   concurrency limit of 1, so every later screening waits in QUEUED for good
   ([Kestra: concurrency](https://kestra.io/docs/workflow-components/concurrency)). Seen on
   2026-12-20: seven screenings queued for 13 hours after the runs above were deleted, until the
   counter was set to 0. Queued runs do not start from that alone; each later run lets one through,
   and those find their catalog screened and stop. The alert "Catalog not screened" opens 45
   minutes after a merged catalog has no screening.

3. Screen the newest catalog by hand, as Kestra would, if it was not screened:

   ```sh
   make job ARGS="screening.run --if-new --workers 1"
   ```

**What did not work** (Kestra 2.0.13)

- Kill, in the UI: the runs stayed in KILLING. The execution becomes KILLED only once
  every task run has finished, and these task runs never reported a result.
- Changing the state of the run or of its task: refused with 409, "execution must be terminated and
  not killed".

## Gaps after the laptop slept

Nothing runs while the computer sleeps, for example with the lid closed. After it wakes, the solar
wind and catalog alerts open for the missed time, and they close by themselves once the poller and
the next ingest have run. The SWPC solar wind files hold the last 24 hours, so the first poll fills a
shorter gap; minutes missed beyond 24 hours stay missing and count against space weather completeness
in `make demo`. To catch up on the catalog at once:

```sh
make pipeline
```
