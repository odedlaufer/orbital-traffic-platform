"""Durable landing: every download is on local disk before anything else happens.

The source state records a request the moment the source answers, and the politeness rules
forbid asking again within the cycle. A run that dies between download and lakeFS commit (the
machine sleeps, Docker restarts) would therefore lose the bytes for a whole cycle, or a whole day
for SATCAT. So each download is first written atomically to
`data/landing/{source}/{group}/{snapshot_id}.body` with a JSON sidecar, and removed only once it
is committed to an ingest branch or found identical to main. A run with landed downloads replays
them instead of contacting the source.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from ingest.bronze import snapshot_id
from ingest.sources import Fetched

LANDING_ROOT = Path("data/landing")


class Landing:
    def __init__(self, root: Path = LANDING_ROOT) -> None:
        self.root = root

    def save(self, source: str, fetched: Fetched) -> Path:
        """Write the download (body, then sidecar) atomically; return the body path."""
        body_path, meta_path = self._paths(source, fetched.group, fetched.fetched_at)
        body_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(body_path, fetched.body)
        meta = {
            "group": fetched.group,
            "url": fetched.url,
            "fetched_at": fetched.fetched_at.isoformat(),
            "etag": fetched.etag,
            "last_modified": fetched.last_modified,
            "sha256": hashlib.sha256(fetched.body).hexdigest(),
            "size_bytes": len(fetched.body),
        }
        _atomic_write(meta_path, json.dumps(meta, indent=2).encode())
        return body_path

    def pending(self, source: str) -> list[Fetched]:
        """Complete landed downloads for `source`, oldest first; incomplete ones are ignored."""
        found: list[Fetched] = []
        for meta_path in (self.root / source).glob("*/*.json"):
            body_path = meta_path.with_suffix(".body")
            meta = json.loads(meta_path.read_text())
            if not body_path.exists():
                continue
            body = body_path.read_bytes()
            if hashlib.sha256(body).hexdigest() != meta["sha256"]:
                continue
            found.append(
                Fetched(
                    group=meta["group"],
                    url=meta["url"],
                    body=body,
                    fetched_at=datetime.fromisoformat(meta["fetched_at"]),
                    etag=meta["etag"],
                    last_modified=meta["last_modified"],
                )
            )
        return sorted(found, key=lambda f: (f.fetched_at, f.group))

    def discard(self, source: str, fetched: Fetched) -> None:
        """Remove a landed download once it is safely in lakeFS (or identical to main)."""
        for path in self._paths(source, fetched.group, fetched.fetched_at):
            path.unlink(missing_ok=True)

    def _paths(self, source: str, group: str, fetched_at: datetime) -> tuple[Path, Path]:
        stem = self.root / source / group / snapshot_id(fetched_at)
        return stem.with_suffix(".body"), stem.with_suffix(".json")


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".landing-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
