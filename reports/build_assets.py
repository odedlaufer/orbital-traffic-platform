"""Quarto pre-render step: write the chart library next to the pages.

Serving it ourselves instead of from a CDN keeps the reports working offline and pins the version
through uv.lock.
"""

from __future__ import annotations

from pathlib import Path

import altair as alt
import vl_convert

BUNDLE = Path(__file__).with_name("vendor") / "vega.js"


def main() -> None:
    version = ".".join(alt.SCHEMA_VERSION.removeprefix("v").split(".")[:2])
    BUNDLE.parent.mkdir(exist_ok=True)
    BUNDLE.write_text(vl_convert.javascript_bundle(vl_version=version))


if __name__ == "__main__":
    main()
