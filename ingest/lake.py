"""lakeFS access: settings, client and repository bootstrap.

Settings are read from the environment and from the `.env` file that `make env`
generates, so local scripts use the same credentials as the compose stack.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import lakefs
from lakefs.client import Client
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class LakeSettings(BaseSettings):
    """Connection and repository settings for lakeFS (env prefix `LAKEFS_`)."""

    model_config = SettingsConfigDict(
        env_prefix="LAKEFS_",
        env_file=".env",
        extra="ignore",
        frozen=True,
    )

    endpoint: str = "http://127.0.0.1:8000"
    access_key_id: str
    secret_access_key: SecretStr
    repository: str = "orbits"
    storage_namespace: str = "s3://lakefs-data/orbits"
    default_branch: str = "main"


def make_client(settings: LakeSettings) -> Client:
    """Build an authenticated lakeFS client."""
    return Client(  # type: ignore[no-untyped-call]  # SDK declares **kwargs only
        host=settings.endpoint,
        username=settings.access_key_id,
        password=settings.secret_access_key.get_secret_value(),
    )


def ensure_repository(client: Client, settings: LakeSettings) -> lakefs.Repository:
    """Create the repository if it does not exist; return it either way."""
    return lakefs.Repository(settings.repository, client=client).create(
        storage_namespace=settings.storage_namespace,
        default_branch=settings.default_branch,
        exist_ok=True,
    )


def put_object(
    branch: lakefs.Branch,
    path: str,
    data: bytes,
    content_type: str,
    metadata: dict[str, str] | None = None,
) -> None:
    """Upload bytes (and optional user metadata) to a branch through the lakeFS API.

    Pre-signed URLs are disabled: they would point at the object store's
    in-cluster hostname, which is not reachable from the host.
    """
    branch.object(path).upload(
        data, mode="wb", pre_sign=False, content_type=content_type, metadata=metadata
    )


def get_object(ref: lakefs.Reference, path: str) -> bytes:
    """Read an object at any reference (branch, tag or commit) through the lakeFS API."""
    with ref.object(path).reader(mode="rb", pre_sign=False) as reader:
        data = reader.read()
    if not isinstance(data, bytes):  # the SDK types read() as str | bytes
        raise TypeError(f"expected bytes from {path!r}, got {type(data).__name__}")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ingest.lake", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the lakeFS repository if missing")
    args = parser.parse_args(argv)

    if args.command == "init":
        settings = LakeSettings()
        repo = ensure_repository(make_client(settings), settings)
        props = repo.properties
        print(
            f"repository {props.id} ready: "
            f"namespace={props.storage_namespace} default_branch={props.default_branch}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
