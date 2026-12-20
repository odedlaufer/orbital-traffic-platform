"""The propagator release is downloaded into the API image only with the pinned SHA-256."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from globe.fetch import RELEASE, ChecksumError, fetch

FILES = {"propagate.js": b"export class Catalog {}", "propagate_bg.wasm": b"\0asm\1\0\0\0"}


def pinned(tmp_path: Path, files: dict[str, bytes]) -> Path:
    release = tmp_path / "release.json"
    sums = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    release.write_text(json.dumps({"repository": "o/r", "tag": "propagate-abc", "sha256": sums}))
    return release


def test_the_release_files_are_written_when_their_sums_match(tmp_path: Path) -> None:
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        return FILES[url.rsplit("/", 1)[1]]

    written = fetch(tmp_path / "pkg", get, pinned(tmp_path, FILES))

    assert asked == [
        "https://github.com/o/r/releases/download/propagate-abc/propagate.js",
        "https://github.com/o/r/releases/download/propagate-abc/propagate_bg.wasm",
    ]
    assert {p.name: p.read_bytes() for p in written} == FILES


def test_nothing_is_written_when_one_sum_differs(tmp_path: Path) -> None:
    release = pinned(tmp_path, FILES)

    def get(url: str) -> bytes:
        name = url.rsplit("/", 1)[1]
        return FILES[name] + (b"changed" if name == "propagate_bg.wasm" else b"")

    with pytest.raises(ChecksumError, match=r"propagate_bg\.wasm of propagate-abc"):
        fetch(tmp_path / "pkg", get, release)
    assert not (tmp_path / "pkg").exists()


def test_the_pinned_release_names_both_files_with_full_sums() -> None:
    pinned_release = json.loads(RELEASE.read_text())

    assert pinned_release["tag"].startswith("propagate-")
    assert set(pinned_release["sha256"]) == {"propagate.js", "propagate_bg.wasm"}
    assert all(len(s) == 64 and int(s, 16) >= 0 for s in pinned_release["sha256"].values())
