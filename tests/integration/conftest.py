"""Shared fixtures for integration tests against the compose stack (`make up`)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import lakefs
import pytest

from ingest.lake import LakeSettings, ensure_repository, make_client


@pytest.fixture
def repo() -> Iterator[lakefs.Repository]:
    """A throwaway lakeFS repository, deleted after the test; `orbits` is never touched."""
    name = f"test-{uuid.uuid4().hex[:8]}"
    settings = LakeSettings(
        repository=name,
        storage_namespace=f"s3://lakefs-data/_test/{name}",
    )
    repository = ensure_repository(make_client(settings), settings)
    yield repository
    repository.delete()
