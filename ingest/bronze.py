"""Bronze layer: raw source responses, byte for byte, with HTTP metadata (FR-CAT2).

GP downloads are stored at `bronze/gp/{group}/{snapshot_id}.json`, SATCAT downloads at
`bronze/satcat/{snapshot_id}.csv`. Provenance (URL, fetch time, validators, SHA-256, run id) is
kept as lakeFS user metadata on the object itself, so the file stays exactly what the source
returned.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

import lakefs

from ingest.celestrak import USER_AGENT
from ingest.lake import put_object
from ingest.sources import Fetched

BRONZE_GP_PREFIX = "bronze/gp"
BRONZE_SATCAT_PREFIX = "bronze/satcat"
JSON = "application/json"
CSV = "text/csv"


@dataclass(frozen=True)
class BronzeWrite:
    group: str
    path: str
    sha256: str
    size_bytes: int


def snapshot_id(ts: datetime) -> str:
    """Sortable, path-safe UTC timestamp, e.g. 20261129T092758Z."""
    if ts.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return ts.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def bronze_path(group: str, fetched_at: datetime) -> str:
    return f"{BRONZE_GP_PREFIX}/{group}/{snapshot_id(fetched_at)}.json"


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def bronze_metadata(fetched: Fetched, run_id: str, source: str = "celestrak") -> dict[str, str]:
    metadata = {
        "source": source,
        "source_url": fetched.url,
        "fetched_at": fetched.fetched_at.astimezone(UTC).isoformat(),
        "http_status": "200",
        "sha256": sha256_hex(fetched.body),
        "user_agent": USER_AGENT,
        "run_id": run_id,
    }
    if fetched.etag:
        metadata["etag"] = fetched.etag
    if fetched.last_modified:
        metadata["last_modified"] = fetched.last_modified
    return metadata


def group_of(path: str) -> str:
    """Group name from a bronze path `bronze/gp/{group}/{snapshot_id}.json`."""
    prefix = f"{BRONZE_GP_PREFIX}/"
    if not path.startswith(prefix) or path.count("/") != 3:  # noqa: PLR2004
        raise ValueError(f"not a bronze GP path: {path!r}")
    return path.split("/")[2]


def latest_object(ref: lakefs.Reference, prefix: str, suffix: str) -> str | None:
    """Newest object under `prefix` ending in `suffix` (snapshot ids sort by time)."""
    latest: str | None = None
    for item in ref.objects(prefix=prefix):
        path = item.path
        if path.endswith(suffix) and (latest is None or path > latest):
            latest = path
    return latest


def latest_bronze_path(ref: lakefs.Reference, group: str) -> str | None:
    """Path of the newest bronze GP snapshot of `group` at `ref`."""
    return latest_object(ref, f"{BRONZE_GP_PREFIX}/{group}/", ".json")


def latest_bronze_sha256(ref: lakefs.Reference, group: str) -> str | None:
    """SHA-256 of the newest bronze snapshot of `group` at `ref`, or None if there is none."""
    latest = latest_bronze_path(ref, group)
    if latest is None:
        return None
    metadata = ref.object(latest).stat().metadata or {}
    return metadata.get("sha256")


def satcat_bronze_path(fetched_at: datetime) -> str:
    return f"{BRONZE_SATCAT_PREFIX}/{snapshot_id(fetched_at)}.csv"


def write_bronze(
    branch: lakefs.Branch, fetched: Fetched, run_id: str, source: str = "celestrak"
) -> BronzeWrite:
    satcat = fetched.group == "satcat"
    path = (
        satcat_bronze_path(fetched.fetched_at)
        if satcat
        else bronze_path(fetched.group, fetched.fetched_at)
    )
    metadata = bronze_metadata(fetched, run_id, source)
    put_object(branch, path, fetched.body, CSV if satcat else JSON, metadata=metadata)
    return BronzeWrite(fetched.group, path, metadata["sha256"], len(fetched.body))
