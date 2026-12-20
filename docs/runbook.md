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
   PY
   ```

   Each run answers 204. The password is read from `.env` and never appears on the command line.

3. Screen the newest catalog by hand, as Kestra would, if it was not screened:

   ```sh
   make job ARGS="screening.run --if-new --workers 2"
   ```

**What did not work** (Kestra 2.0.13)

- Kill, in the UI: the runs stayed in KILLING. The execution becomes KILLED only once
  every task run has finished, and these task runs never reported a result.
- Changing the state of the run or of its task: refused with 409, "execution must be terminated and
  not killed".
