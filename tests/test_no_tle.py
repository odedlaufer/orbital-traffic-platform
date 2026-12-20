"""FR-CAT3 / ADR-0002: no TLE parsing anywhere in the codebase.

Complements the ruff `banned-api` rule (which blocks TLE-only modules) by catching TLE entry
points that are methods or URL parameters rather than imports.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".venv", ".git", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
FORBIDDEN = re.compile(
    r"twoline2rv|tle_file|parse_tle|export_tle|FORMAT=tle|format=['\"]?tle\b",
    re.IGNORECASE,
)


def python_files() -> list[Path]:
    return [
        path
        for path in ROOT.rglob("*.py")
        if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts)
        and path != Path(__file__).resolve()
    ]


def test_scan_covers_the_code() -> None:
    assert (ROOT / "ingest" / "omm.py") in python_files()


def test_no_tle_entry_points() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in python_files()
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if FORBIDDEN.search(line)
    ]

    assert offenders == [], "TLE usage found:\n" + "\n".join(offenders)
