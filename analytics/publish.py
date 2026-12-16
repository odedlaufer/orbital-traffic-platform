"""Puts finished tables on main in one step (FR-WAP4): all of them or none."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

import lakefs
import pyarrow as pa

from ingest.bronze import snapshot_id
from ingest.lake import get_object, put_object
from ingest.silver import PARQUET, from_parquet, to_parquet


def publish_tables(  # noqa: PLR0913
    repo: lakefs.Repository,
    commit_id: str,
    tables: Mapping[str, pa.Table],
    title: str,
    *,
    metadata: Mapping[str, str] | None = None,
    now: datetime | None = None,
    default_branch: str = "main",
) -> str:
    """Write `tables` (by path) to an `analytics-*` branch from `commit_id`, and merge it."""
    run_id = f"analytics-{snapshot_id(now or datetime.now(UTC))}"
    branch = repo.branch(run_id).create(source_reference=commit_id)
    for path, table in tables.items():
        put_object(branch, path, to_parquet(table), PARQUET)
    about = {"run_id": run_id, "source_commit": commit_id} | dict(metadata or {})
    branch.commit(message=f"analytics: {title}", metadata=about)
    merge_commit = branch.merge_into(
        repo.branch(default_branch), message=f"publish({run_id}): {title}", metadata=about
    )
    branch.delete()
    return merge_commit


def already_published(ref: lakefs.Reference, tables: Mapping[str, pa.Table]) -> bool:
    """Whether `ref` holds exactly these tables."""
    return all(
        ref.object(path).exists()
        and from_parquet(get_object(ref, path), table.schema).equals(table)
        for path, table in tables.items()
    )
