"""When the last screening started and how it ended, for the alert "Screening slow" (ADR-0017).

`data/state/screening.json` is written when a screening starts and again when it ends. A process
that is killed never writes the end, so its start stays there and the alert stays open until the
next screening starts.
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

DEFAULT_PATH = Path("data/state/screening.json")


class ScreeningMarker(BaseModel):
    catalog: str
    started_at: datetime
    finished_at: datetime | None = None
    outcome: str | None = None  # published, blocked, not published, failed

    @property
    def seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


def write(marker: ScreeningMarker, path: Path = DEFAULT_PATH) -> None:
    """Atomically: a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".screening-", suffix=".json")
    with os.fdopen(fd, "w") as file:
        file.write(marker.model_dump_json(indent=2))
    Path(tmp).replace(path)


def read(path: Path = DEFAULT_PATH) -> ScreeningMarker | None:
    if not path.exists():
        return None
    return ScreeningMarker.model_validate_json(path.read_text())
