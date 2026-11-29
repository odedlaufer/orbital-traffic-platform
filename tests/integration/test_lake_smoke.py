"""Phase 0 gate: branch, write Parquet, commit, merge to main, read back.

Runs against the compose stack (`make up`) in a throwaway repository that is
deleted afterwards, so the `orbits` repository is never touched.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator

import lakefs
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.lake import LakeSettings, ensure_repository, get_object, make_client, put_object

pytestmark = pytest.mark.integration

PARQUET = "application/vnd.apache.parquet"
PATH = "silver/smoke/sample.parquet"


@pytest.fixture
def repo() -> Iterator[lakefs.Repository]:
    name = f"smoke-{uuid.uuid4().hex[:8]}"
    settings = LakeSettings(
        repository=name,
        storage_namespace=f"s3://lakefs-data/_smoke/{name}",
    )
    repository = ensure_repository(make_client(settings), settings)
    yield repository
    repository.delete()


def sample_table() -> pa.Table:
    """Two objects, one with a 6-digit catalog number (must survive as int64)."""
    return pa.table(
        {
            "norad_id": pa.array([25544, 100123], type=pa.int64()),
            "object_name": pa.array(["ISS (ZARYA)", "SIX-DIGIT TEST OBJECT"]),
        }
    )


def to_parquet(table: pa.Table) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


def from_parquet(data: bytes) -> pa.Table:
    return pq.read_table(io.BytesIO(data))


def test_branch_write_merge_roundtrip(repo: lakefs.Repository) -> None:
    table = sample_table()
    main = repo.branch("main")
    branch = repo.branch("ingest-smoke").create(source_reference="main")

    put_object(branch, PATH, to_parquet(table), PARQUET)
    assert not main.object(PATH).exists(), "uncommitted branch data leaked into main"

    commit = branch.commit(message="smoke: write sample", metadata={"run_id": "smoke"})
    assert not main.object(PATH).exists(), "committed branch data visible on main before merge"

    branch.merge_into(main)

    merged = from_parquet(get_object(main, PATH))
    assert merged.equals(table)
    assert merged.schema.field("norad_id").type == pa.int64()

    commit_id = commit.get_commit().id
    assert from_parquet(get_object(repo.ref(commit_id), PATH)).equals(table), (
        "data must be readable by commit id (FR-WAP4)"
    )
    assert commit_id in {c.id for c in main.log(max_amount=5)}
