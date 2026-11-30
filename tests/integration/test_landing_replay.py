"""A run that dies after the download is finished by the next run, without a second request."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import lakefs
import pytest

import ingest.run
from ingest.bronze import sha256_hex
from ingest.celestrak import CelesTrakClient, StateStore
from ingest.lake import get_object
from ingest.landing import Landing
from ingest.run import RunStatus, ingest_gp, ingest_satcat
from tests.factories import omm_record
from tests.test_satcat import DEBRIS, ISS, SIX_DIGIT, csv
from validate.publish import audit_and_publish

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 30, 11, 23, tzinfo=UTC)
BODY = json.dumps([omm_record(NORAD_CAT_ID=i) for i in range(1, 41)]).encode()


class Server:
    """Fake source that counts requests."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.requests = 0

    def client(self, tmp_path: Path) -> CelesTrakClient:
        def handler(_: httpx.Request) -> httpx.Response:
            self.requests += 1
            return httpx.Response(200, content=self.body)

        http = httpx.Client(transport=httpx.MockTransport(handler))
        return CelesTrakClient(StateStore(tmp_path / "s.json"), http=http, now=lambda: T0)


def crash(*_: object, **__: object) -> None:
    raise RuntimeError("machine went to sleep")


def test_gp_download_survives_a_crash(
    repo: lakefs.Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, landing = Server(BODY), Landing(tmp_path / "landing")
    client = server.client(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(ingest.run, "write_bronze", crash)
        with pytest.raises(RuntimeError):
            ingest_gp(["g"], client=client, repo=repo, now=lambda: T0, landing=landing)
    assert server.requests == 1
    assert len(landing.pending("celestrak")) == 1

    later = datetime(2026, 11, 30, 12, 11, tzinfo=UTC)
    result = ingest_gp(["g"], client=client, repo=repo, now=lambda: later, landing=landing)

    assert server.requests == 1  # replayed from disk, not fetched again
    assert result.status is RunStatus.COMMITTED
    assert result.replayed == ["g"]
    assert result.branch is not None
    bronze = get_object(repo.branch(result.branch), "bronze/gp/g/20261130T112300Z.json")
    assert sha256_hex(bronze) == sha256_hex(BODY)
    assert landing.pending("celestrak") == []


def test_satcat_download_survives_a_crash(
    repo: lakefs.Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, landing = Server(csv(ISS, SIX_DIGIT, DEBRIS)), Landing(tmp_path / "landing")
    client = server.client(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(ingest.run, "write_satcat", crash)
        with pytest.raises(RuntimeError):
            ingest_satcat(client=client, repo=repo, now=lambda: T0, landing=landing)

    later = datetime(2026, 11, 30, 12, 11, tzinfo=UTC)
    result = ingest_satcat(client=client, repo=repo, now=lambda: later, landing=landing)

    assert server.requests == 1
    assert result.status is RunStatus.COMMITTED
    assert result.replayed == ["satcat"]
    assert result.branch is not None
    assert audit_and_publish(repo, result.branch, now=T0).merged
    assert repo.branch("main").object("bronze/satcat/20261130T112300Z.csv").exists()
    assert landing.pending("satcat") == []


def test_download_identical_to_main_is_discarded(repo: lakefs.Repository, tmp_path: Path) -> None:
    landing = Landing(tmp_path / "landing")
    first = ingest_gp(
        ["g"],
        client=Server(BODY).client(tmp_path / "a"),
        repo=repo,
        now=lambda: T0,
        landing=landing,
    )
    assert first.branch is not None
    assert audit_and_publish(repo, first.branch, now=T0).merged

    again = ingest_gp(
        ["g"],
        client=Server(BODY).client(tmp_path / "b"),
        repo=repo,
        now=lambda: T0,
        landing=landing,
    )

    assert again.status is RunStatus.NOTHING_NEW
    assert again.unchanged == ["g"]
    assert landing.pending("celestrak") == []
