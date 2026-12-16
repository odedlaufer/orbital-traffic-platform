"""Draws the charts of the Markdown documents as SVG files in docs/images (`make doc-images`)."""

from __future__ import annotations

from pathlib import Path

import altair as alt
import pandas as pd
import vl_convert
from charts import (
    BLUE,
    INK,
    LEVEL_NAMES,
    LEVELS,
    MUTED,
    level_color,
    load,
    storm_response_chart,
)

IMAGES = Path(__file__).parents[1] / "docs" / "images"


def speed_up_chart(benchmarks: pd.DataFrame) -> alt.LayerChart:
    """BM-2: measured speed-up against a perfect one."""
    frame = benchmarks[benchmarks.benchmark == "BM-2"].copy()
    frame["workers"] = frame.variant.str.split().str[0].astype(int)
    frame["label"] = frame.seconds.map("{:.0f} s".format)
    most = int(frame.workers.max())
    x = alt.X(
        "workers:Q",
        title="Workers",
        scale=alt.Scale(domain=[0, most + 1]),
        axis=alt.Axis(values=frame.workers.tolist(), format="d"),
    )
    y = alt.Y("speed_up:Q", title="Times faster than one worker", scale=alt.Scale(domain=[0, most]))
    measured = alt.Chart(frame).encode(x=x, y=y)
    perfect = pd.DataFrame({"workers": [1, most], "speed_up": [1, most]})
    name = pd.DataFrame({"workers": [11], "speed_up": [11], "text": ["Perfect speed-up"]})
    return (
        alt.Chart(perfect)
        .mark_line(color=MUTED, strokeDash=[4, 4], strokeWidth=1.5)
        .encode(x=x, y=y)
        + alt.Chart(name)
        .mark_text(align="right", dx=-10, color=MUTED)
        .encode(x=x, y=y, text="text:N")
        + measured.mark_line(color=BLUE, strokeWidth=2)
        + measured.mark_point(color=BLUE, filled=True, size=70, opacity=1)
        + measured.mark_text(align="left", dx=6, dy=13, color=INK).encode(text="label:N")
    ).properties(width=560, height=340, padding=12)


def storm_image(response: pd.DataFrame, band_km: int = 700) -> alt.LayerChart:
    """The chart of the storm page, with names in the picture instead of an HTML legend."""
    chart = storm_response_chart(response, band_km)
    names = pd.DataFrame(
        {
            "storm_level": LEVELS[:0:-1],
            "name": LEVEL_NAMES[:0:-1],
            "row": range(len(LEVELS) - 1),
        }
    )
    key = alt.Chart(names).encode(
        x=alt.datum(10),
        y=alt.Y("row:O", axis=None, scale=alt.Scale(range=[8, 68])),
        text="name:N",
    )
    style = {"align": "right", "fontWeight": "bold"}
    behind = key.mark_text(**style, stroke="#ffffff", strokeWidth=6)  # hides the grid line
    return (
        alt.layer(chart, behind, key.mark_text(**style).encode(color=level_color()))
        .resolve_scale(y="independent")
        .properties(width=560, height=320, padding=12)
    )


def main() -> None:
    IMAGES.mkdir(exist_ok=True)
    charts = {
        "screening-speed-up": speed_up_chart(load("benchmarks")),
        "storm-response": storm_image(load("storm_response")),
    }
    for name, chart in charts.items():
        svg = vl_convert.vegalite_to_svg(chart.to_json())
        (IMAGES / f"{name}.svg").write_text(svg.rstrip() + "\n")


if __name__ == "__main__":
    main()
