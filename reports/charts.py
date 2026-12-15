"""Charts and text helpers for the reports. Colours follow the object class on every chart."""

from __future__ import annotations

import html
import itertools
import json
from pathlib import Path

import altair as alt
import pandas as pd
from IPython.display import Markdown

DATA = Path(__file__).with_name("data")

INK, MUTED, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
BLUE, ORANGE, AQUA, YELLOW, GRAY = "#257de0", "#f47230", "#00b894", "#f2a600", "#a8a8a8"

CLASSES = ["Active satellite", "Inactive satellite", "Rocket body", "Debris", "Unknown"]
CLASS_COLORS = [BLUE, ORANGE, AQUA, YELLOW, GRAY]
TYPE_TO_CLASS = {"R/B": "Rocket body", "DEB": "Debris", "UNK": "Unknown"}
OWNERS = {
    "US": "United States",
    "PRC": "China",
    "CIS": "Russia / former USSR",
    "UK": "United Kingdom",
    "FR": "France",
    "JPN": "Japan",
    "IND": "India",
    "ESA": "ESA",
    "GER": "Germany",
    "CA": "Canada",
    "IT": "Italy",
    "SKOR": "South Korea",
    "UNK": "Unknown",
}
COUNT_AXIS = alt.Axis(format=",.0f", tickCount=5)
_chart_ids = itertools.count(1)


@alt.theme.register("orbital", enable=True)
def _theme() -> alt.theme.ThemeConfig:
    font = 'system-ui, -apple-system, "Segoe UI", sans-serif'
    label = {"labelColor": MUTED, "titleColor": MUTED, "labelFontSize": 12, "titleFontSize": 12}
    return {
        "config": {
            "font": font,
            "background": "#ffffff",
            "autosize": {"type": "fit-x", "contains": "padding"},
            "view": {"stroke": None},
            "axis": label | {"titleFontWeight": "normal", "labelPadding": 6},
            "axisX": {"grid": False, "domainColor": AXIS, "tickColor": AXIS},
            "axisY": {"gridColor": GRID, "domain": False, "ticks": False},
            "legend": label | {"orient": "top", "title": None, "symbolType": "square"},
            "text": {"font": font, "fontSize": 12, "color": INK},
        }
    }


def raw_html(text: str) -> Markdown:
    """HTML for the page as a raw block. As plain HTML output, Quarto would add CDN scripts."""
    return Markdown(f"```{{=html}}\n{text}\n```")


def show(chart: alt.Chart | alt.LayerChart, description: str) -> Markdown:
    """Embed a chart as SVG with the bundled library; `description` is its text alternative."""
    name = f"chart-{next(_chart_ids)}"
    spec = chart.properties(description=description).to_json(indent=None).replace("</", "<\\/")
    options = json.dumps({"actions": False, "renderer": "svg"})
    return raw_html(
        f'<div id="{name}" class="chart"></div>'
        f'<script>vegaEmbed("#{name}", {spec}, {options});</script>'
    )


def load(table: str) -> pd.DataFrame:
    # "NA" and similar codes are values here, not missing data.
    return pd.read_csv(DATA / f"{table}.csv", keep_default_na=False, na_values=[""])


def by_class(frame: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Split payloads into active and inactive satellites and name the other object types."""
    payloads = frame[frame.object_type == "PAY"]
    rest = frame[frame.object_type != "PAY"]
    parts = [
        payloads.assign(object_class=CLASSES[0], count=payloads.active_payloads),
        payloads.assign(object_class=CLASSES[1], count=payloads.objects - payloads.active_payloads),
        rest.assign(object_class=rest.object_type.map(TYPE_TO_CLASS), count=rest.objects),
    ]
    merged = pd.concat(parts).groupby([*keys, "object_class"], as_index=False)["count"].sum()
    merged["order"] = merged.object_class.map(CLASSES.index)
    return merged


def class_color() -> alt.Color:
    """Object classes; the legend is HTML (`class_legend`) so that it wraps on small screens."""
    return alt.Color(
        "object_class:N", scale=alt.Scale(domain=CLASSES, range=CLASS_COLORS), legend=None
    )


def class_legend() -> Markdown:
    items = "".join(
        f'<span><i style="background:{color}"></i>{name}</span>'
        for name, color in zip(CLASSES, CLASS_COLORS, strict=True)
    )
    return raw_html(f'<div class="legend">{items}</div>')


def growth_chart(growth: pd.DataFrame) -> alt.LayerChart:
    names = {"PAY": "Satellites", "R/B": "Rocket bodies"}
    frame = growth.assign(series=growth.object_type.map(names))
    color = alt.Color("series:N", scale=alt.Scale(domain=[*names.values()], range=[BLUE, AQUA]))
    years = alt.Scale(domain=[int(frame.year.min()), int(frame.year.max())], nice=False)
    x = alt.X("year:Q", title=None, scale=years, axis=alt.Axis(format="d", tickCount=6))
    y = alt.Y("in_orbit:Q", title="In orbit at year end", axis=COUNT_AXIS)
    tooltip = [
        alt.Tooltip("year:Q", title="Year", format="d"),
        alt.Tooltip("series:N", title="Type"),
        alt.Tooltip("in_orbit:Q", title="In orbit", format=","),
        alt.Tooltip("launched:Q", title="Launched", format=","),
        alt.Tooltip("decayed:Q", title="Re-entered", format=","),
    ]
    base = alt.Chart(frame)
    last = base.transform_filter(alt.datum.year == int(frame.year.max()))
    lines = base.mark_line(strokeWidth=2, strokeJoin="round").encode(x=x, y=y, color=color)
    hover = base.mark_point(size=160, opacity=0).encode(x=x, y=y, tooltip=tooltip)
    dots = last.mark_point(size=70, filled=True, opacity=1, stroke="#ffffff", strokeWidth=2)
    values = last.mark_text(align="left", dx=8).encode(
        x=x, y=y, text=alt.Text("in_orbit:Q", format=",")
    )
    layers = alt.layer(lines, hover, dots.encode(x=x, y=y, color=color), values)
    return layers.properties(
        width="container", height=300, padding={"left": 0, "right": 56, "top": 5, "bottom": 5}
    )


def flow_chart(growth: pd.DataFrame, since: int = 2000) -> alt.Chart:
    payloads = growth[(growth.object_type == "PAY") & (growth.year >= since)]
    frame = payloads.rename(columns={"launched": "Launched", "decayed": "Re-entered"}).melt(
        "year", ["Launched", "Re-entered"], "flow", "satellites"
    )
    colors = alt.Scale(domain=["Launched", "Re-entered"], range=[BLUE, ORANGE])
    return (
        alt.Chart(frame)
        .mark_bar(cornerRadiusEnd=2)
        .encode(
            x=alt.X("year:O", title=None, axis=alt.Axis(labelAngle=0, labelOverlap=True)),
            xOffset=alt.XOffset("flow:N", scale=alt.Scale(paddingInner=0.15)),
            y=alt.Y("satellites:Q", title="Satellites per year", axis=COUNT_AXIS),
            color=alt.Color("flow:N", scale=colors),
            tooltip=[
                alt.Tooltip("year:O", title="Year"),
                alt.Tooltip("flow:N", title="Flow"),
                alt.Tooltip("satellites:Q", title="Satellites", format=","),
            ],
        )
        .properties(width="container", height=260)
    )


def altitude_chart(bands: pd.DataFrame) -> alt.Chart:
    frame = by_class(bands, ["band_km"])
    frame["band_end"] = frame.band_km + 50
    frame["band"] = frame.band_km.astype(str) + "\N{EN DASH}" + frame.band_end.astype(str) + " km"
    return (
        alt.Chart(frame)
        .mark_bar(orient="vertical", stroke="#ffffff", strokeWidth=1)
        .encode(
            x=alt.X(
                "band_km:Q",
                bin="binned",
                title="Mean altitude (km)",
                axis=alt.Axis(format=",.0f", tickCount=8),
            ),
            x2="band_end:Q",
            y=alt.Y("count:Q", stack="zero", title="Objects per 50 km band", axis=COUNT_AXIS),
            color=class_color(),
            order="order:Q",
            tooltip=[
                alt.Tooltip("band:N", title="Altitude"),
                alt.Tooltip("object_class:N", title="Type"),
                alt.Tooltip("count:Q", title="Objects", format=","),
            ],
        )
        .properties(width="container", height=320)
    )


def constellation_chart(constellations: pd.DataFrame) -> alt.LayerChart:
    frame = constellations[constellations.constellation != "Other"]
    base = alt.Chart(frame).encode(
        y=alt.Y("constellation:N", sort="-x", title=None),
        x=alt.X("active_payloads:Q", title=None, axis=None),
        tooltip=[
            alt.Tooltip("constellation:N", title="Constellation"),
            alt.Tooltip("active_payloads:Q", title="Active satellites", format=","),
            alt.Tooltip("payloads:Q", title="In orbit", format=","),
            alt.Tooltip("share_of_active:Q", title="Share of all active", format=".1%"),
        ],
    )
    bars = base.mark_bar(color=BLUE, height=16, cornerRadiusEnd=4)
    values = base.mark_text(align="left", dx=6).encode(
        text=alt.Text("active_payloads:Q", format=",")
    )
    return (bars + values).properties(
        width="container",
        height=alt.Step(26),
        padding={"left": 0, "right": 50, "top": 5, "bottom": 5},
    )


def owner_chart(population: pd.DataFrame, top: int = 8) -> alt.LayerChart:
    known = population[population.owner != "UNK"]
    leaders = known.groupby("owner").objects.sum().nlargest(top).index
    frame = by_class(known[known.owner.isin(leaders)], ["owner"])
    frame["owner_name"] = frame.owner.map(OWNERS).fillna(frame.owner)
    totals = frame.groupby("owner_name", as_index=False)["count"].sum()
    names = totals.sort_values("count", ascending=False).owner_name.tolist()
    y = alt.Y("owner_name:N", sort=names, title=None)
    bars = (
        alt.Chart(frame)
        .mark_bar(height=18, stroke="#ffffff", strokeWidth=0.5)
        .encode(
            y=y,
            x=alt.X("count:Q", stack="zero", title=None, axis=None),
            color=class_color(),
            order="order:Q",
            tooltip=[
                alt.Tooltip("owner_name:N", title="Owner"),
                alt.Tooltip("object_class:N", title="Type"),
                alt.Tooltip("count:Q", title="Objects", format=","),
            ],
        )
    )
    values = (
        alt.Chart(totals)
        .mark_text(align="left", dx=6)
        .encode(y=y, x="count:Q", text=alt.Text("count:Q", format=","))
    )
    return (bars + values).properties(
        width="container",
        height=alt.Step(28),
        padding={"left": 0, "right": 50, "top": 5, "bottom": 5},
    )


def lead_figures(figures: list[tuple[str, str]]) -> str:
    cells = "".join(
        f"<div><strong>{html.escape(value)}</strong><span>{html.escape(label)}</span></div>"
        for value, label in figures
    )
    return f'<div class="lead-figures">{cells}</div>'


def data_table(frame: pd.DataFrame, *, collapsed: bool = True) -> str:
    """Numbers as a table; next to a chart it is collapsed."""
    formatted = frame.map(lambda v: f"{v:,}" if isinstance(v, int | float) else v)
    if "Year" in frame:
        formatted["Year"] = frame["Year"].astype(str)
    body = formatted.to_html(index=False, border=0, justify="right")
    table = f'<div class="numbers">{body}</div>'
    return f"<details><summary>Show the numbers</summary>{table}</details>" if collapsed else table


def class_table(frame: pd.DataFrame, key: str, title: str) -> pd.DataFrame:
    """Objects by class, one row per `key`, for `data_table`."""
    wide = by_class(frame, [key]).pivot_table(
        index=key, columns="object_class", values="count", fill_value=0, aggfunc="sum"
    )
    wide = wide.reindex(columns=CLASSES, fill_value=0).astype(int)
    wide["Total"] = wide.sum(axis=1)
    return wide.rename_axis(title, axis=0).rename_axis(None, axis=1).reset_index()
