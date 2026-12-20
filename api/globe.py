"""The globe page (FR-VIS1, ADR-0016): its HTML and files, served next to the API.

The page loads CesiumJS from a public CDN, uses the imagery that ships with CesiumJS (no account),
and computes positions with the propagator release that the image downloaded into `pkg/`.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

WEB = Path(__file__).resolve().parent.parent / "globe" / "web"
CESIUM_URL = "https://cdn.jsdelivr.net/npm/cesium@1.148.1/Build/Cesium/"


def add_globe(app: FastAPI, web: Path = WEB, cesium_url: str | None = None) -> None:
    """`/globe` and `/globe/static/...`; `GLOBE_CESIUM_URL` replaces the CDN, e.g. for tests."""
    url = cesium_url or os.environ.get("GLOBE_CESIUM_URL") or CESIUM_URL
    if not url.endswith("/"):
        raise ValueError(f"the CesiumJS URL must end with '/': {url}")

    @app.get("/globe", response_class=HTMLResponse, include_in_schema=False)
    def globe_page() -> HTMLResponse:
        return HTMLResponse((web / "index.html").read_text().replace("__CESIUM__", url))

    app.mount("/globe/static", StaticFiles(directory=web, check_dir=False), name="globe-static")
