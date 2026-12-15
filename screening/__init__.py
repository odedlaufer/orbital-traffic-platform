"""Conjunction screening: close approaches between catalogued objects (ADR-0009)."""

import os

# Ray reads these when it is first imported. Its workers run on this machine and import the project
# from its folder; because the process is started by `uv run`, Ray would otherwise package and
# upload that folder, including data/. The second setting turns its telemetry off.
os.environ.setdefault("RAY_ENABLE_UV_RUN_RUNTIME_ENV", "0")
os.environ.setdefault("RAY_USAGE_STATS_ENABLED", "0")
