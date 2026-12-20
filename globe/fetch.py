"""Download the pinned propagator release into the API image and check it (ADR-0016).

`python -m globe.fetch DIR` writes `propagate.js` and `propagate_bg.wasm` of the release named in
`globe/release.json` into DIR, but only if each file has the SHA-256 written there. GitHub serves
release files through a redirect, which `urllib` follows.
"""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

RELEASE = Path(__file__).parent / "release.json"
URL = "https://github.com/{repository}/releases/download/{tag}/{name}"
TIMEOUT_S = 60


class ChecksumError(Exception):
    pass


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response:
        data: bytes = response.read()
        return data


def fetch(
    target: Path, get: Callable[[str], bytes] = download, release: Path = RELEASE
) -> list[Path]:
    """Every file of the release, checked, written to `target`; nothing is written on a mismatch."""
    pinned = json.loads(release.read_text())
    files: dict[str, bytes] = {}
    for name, expected in pinned["sha256"].items():
        data = get(URL.format(repository=pinned["repository"], tag=pinned["tag"], name=name))
        found = hashlib.sha256(data).hexdigest()
        if found != expected:
            raise ChecksumError(f"{name} of {pinned['tag']}: SHA-256 {found}, expected {expected}")
        files[name] = data
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, data in files.items():
        (target / name).write_bytes(data)
        written.append(target / name)
    return written


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m globe.fetch DIR", file=sys.stderr)
        return 2
    for path in fetch(Path(args[0])):
        print(f"{path}: {path.stat().st_size} bytes, checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
