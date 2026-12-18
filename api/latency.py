"""API latency against the target of the PRD: p95 below 300 ms (`make api-latency`).

Calls every endpoint of the running API many times with varied parameters, one request after the
other, and writes the times to `reports/data/api_latency.csv`. Exit code 2 if a p95 is too high.
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np

TARGET_MS = 300.0
OUTPUT = Path("reports/data/api_latency.csv")
COLUMNS = ("endpoint", "requests", "p50_ms", "p95_ms", "max_ms")


def sample_ids(client: httpx.Client) -> list[int]:
    """Catalog numbers that have approaches, so every request finds something."""
    body = client.get("/conjunctions", params={"limit": 1000, "constellations": True}).json()
    ids = {a[side] for a in body["approaches"] for side in ("primary_id", "secondary_id")}
    if not ids:
        raise SystemExit("the API has no approaches to sample objects from")
    return sorted(ids)


def requests(ids: list[int], seed: int = 1) -> dict[str, Callable[[], tuple[str, dict[str, str]]]]:
    rng = random.Random(seed)
    now = datetime.now(UTC)

    def window() -> dict[str, str]:
        start = now + timedelta(hours=rng.uniform(-6, 60))
        end = start + timedelta(hours=rng.choice([1, 6, 24]))
        return {"from": start.isoformat(), "to": end.isoformat(), "max_km": str(rng.choice([1, 5]))}

    return {
        "/objects/{id}": lambda: (f"/objects/{rng.choice(ids)}", {}),
        "/objects/{id}/position": lambda: (
            f"/objects/{rng.choice(ids)}/position",
            {"t": (now + timedelta(minutes=rng.uniform(-60, 60))).isoformat()},
        ),
        "/conjunctions (time window)": lambda: ("/conjunctions", window()),
        "/conjunctions (one object)": lambda: ("/conjunctions", {"object": str(rng.choice(ids))}),
        "/population": lambda: ("/population", {}),
        "/space-weather/latest": lambda: ("/space-weather/latest", {}),
    }


def measure(
    client: httpx.Client, make: Callable[[], tuple[str, dict[str, str]]], count: int
) -> list[float]:
    times = []
    for _ in range(count):
        url, params = make()
        started = time.perf_counter()
        response = client.get(url, params=params)
        times.append((time.perf_counter() - started) * 1000)
        if response.status_code != httpx.codes.OK:
            raise SystemExit(f"{response.status_code} for {url} {params}: {response.text[:200]}")
    return times


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m api.latency", description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8081")
    parser.add_argument("--requests", type=int, default=200, help="per endpoint")
    args = parser.parse_args(argv)

    with httpx.Client(base_url=args.url, timeout=10.0) as client:
        health = client.get("/health").json()
        if not health["serving"]:
            print(
                f"NOT MEASURED: the API serves nothing yet ({health['problem']})", file=sys.stderr
            )
            return 1
        print(f"API at {args.url}, commit {health['commit'][:12]}, {health['objects']} objects")
        ids = sample_ids(client)
        rows = []
        for name, make in requests(ids).items():
            measure(client, make, 5)  # warm up
            times = np.array(measure(client, make, args.requests))
            p50, p95 = np.percentile(times, [50, 95])
            rows.append((name, len(times), round(p50, 1), round(p95, 1), round(times.max(), 1)))
            flag = "ok  " if p95 < TARGET_MS else "SLOW"
            print(
                f"  {flag} {name:30s} p50 {p50:6.1f} ms  p95 {p95:6.1f} ms  "
                f"max {times.max():6.1f} ms"
            )
    with OUTPUT.open("w", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(rows)
    print(f"  written to {OUTPUT}")
    return 0 if all(row[3] < TARGET_MS for row in rows) else 2


if __name__ == "__main__":
    sys.exit(main())
