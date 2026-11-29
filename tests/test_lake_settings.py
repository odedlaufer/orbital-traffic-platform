"""Unit tests for lakeFS settings (no running services needed)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from ingest.lake import LakeSettings, make_client

ENV_KEYS = (
    "LAKEFS_ENDPOINT",
    "LAKEFS_ACCESS_KEY_ID",
    "LAKEFS_SECRET_ACCESS_KEY",
    "LAKEFS_REPOSITORY",
    "LAKEFS_STORAGE_NAMESPACE",
    "LAKEFS_DEFAULT_BRANCH",
)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run each test with no LAKEFS_* variables and no .env in the working directory."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


def test_defaults_with_required_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAKEFS_ACCESS_KEY_ID", "AKIATEST")
    monkeypatch.setenv("LAKEFS_SECRET_ACCESS_KEY", "s3cret")

    settings = LakeSettings()

    assert settings.endpoint == "http://127.0.0.1:8000"
    assert settings.repository == "orbits"
    assert settings.storage_namespace == "s3://lakefs-data/orbits"
    assert settings.default_branch == "main"


def test_missing_credentials_fail_fast() -> None:
    with pytest.raises(ValidationError) as exc:
        LakeSettings()

    missing = {err["loc"][0] for err in exc.value.errors()}
    assert missing == {"access_key_id", "secret_access_key"}


def test_reads_dotenv_and_ignores_unrelated_keys(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "POSTGRES_PASSWORD=unrelated\n"
        "LAKEFS_ACCESS_KEY_ID=AKIAFROMFILE\n"
        "LAKEFS_SECRET_ACCESS_KEY=fromfile\n"
    )

    settings = LakeSettings()

    assert settings.access_key_id == "AKIAFROMFILE"
    assert settings.secret_access_key.get_secret_value() == "fromfile"


def test_secret_is_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAKEFS_ACCESS_KEY_ID", "AKIATEST")
    monkeypatch.setenv("LAKEFS_SECRET_ACCESS_KEY", "s3cret")

    assert "s3cret" not in repr(LakeSettings())


def test_client_uses_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAKEFS_ENDPOINT", "http://lakefs.test:8000")
    monkeypatch.setenv("LAKEFS_ACCESS_KEY_ID", "AKIATEST")
    monkeypatch.setenv("LAKEFS_SECRET_ACCESS_KEY", "s3cret")

    client = make_client(LakeSettings())

    assert client.config.host == "http://lakefs.test:8000/api/v1"
    assert client.config.username == "AKIATEST"
    assert client.config.password == "s3cret"
