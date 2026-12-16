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
# Ordered by strength: one hue, light to dark.
LEVELS = ["calm days", "G1", "G2", "G3 or more"]
LEVEL_COLORS = [GRAY, "#8fbcf0", BLUE, "#0b3a75"]
LEVEL_NAMES = ["Calm days (control)", "G1, minor storm", "G2, moderate", "G3 or more, strong"]
TIMES_AS_FAST = "Times as fast as on a calm day"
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
    return _legend(CLASSES, CLASS_COLORS)


def level_legend(first: int = 0) -> Markdown:
    """Storm levels; `first=1` leaves out the control."""
    return _legend(LEVEL_NAMES[first:], LEVEL_COLORS[first:])


def _legend(names: list[str], colors: list[str]) -> Markdown:
    items = "".join(
        f'<span><i style="background:{color}"></i>{name}</span>'
        for name, color in zip(names, colors, strict=True)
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


def level_color() -> alt.Color:
    return alt.Color(
        "storm_level:N", scale=alt.Scale(domain=LEVELS, range=LEVEL_COLORS), legend=None
    )


def band_name(band_km: int) -> str:
    return f"{band_km}\u2013{1000 if band_km == 800 else band_km + 100} km"  # noqa: PLR2004


def storm_tooltip() -> list[alt.Tooltip]:
    return [
        alt.Tooltip("storm_level:N", title="Storms"),
        alt.Tooltip("factor:Q", title="Times as fast", format=".2f"),
        alt.Tooltip("factor_low:Q", title="95% range from", format=".2f"),
        alt.Tooltip("factor_high:Q", title="to", format=".2f"),
        alt.Tooltip("storms:Q", title="Number of storms"),
    ]


def storm_response_chart(response: pd.DataFrame, band_km: int) -> alt.LayerChart:
    """Times as fast as on a calm day, per day around the start of a storm."""
    frame = response[(response.band_km == band_km) & response.storm_level.isin(LEVELS[1:])]
    strong = frame[frame.storm_level == LEVELS[-1]]
    x = alt.X(
        "day:Q",
        title="Days since the storm began",
        axis=alt.Axis(
            values=list(range(-4, 11, 2)),
            labelExpr="datum.value == 0 ? '0' : format(datum.value, '+d')",
        ),
        scale=alt.Scale(domain=[-5, 10], nice=False),
    )
    y = alt.Y("factor:Q", title=TIMES_AS_FAST, axis=alt.Axis(tickCount=5))
    calm = alt.Chart(pd.DataFrame({"factor": [1]})).mark_rule(color=MUTED, strokeDash=[4, 4])
    return (
        alt.Chart(strong)
        .mark_area(color=LEVEL_COLORS[-1], opacity=0.12)
        .encode(x=x, y=alt.Y("factor_low:Q", title=TIMES_AS_FAST), y2="factor_high:Q")
        + calm.encode(y="factor:Q")
        + alt.Chart(frame).mark_line(strokeWidth=2).encode(x=x, y=y, color=level_color())
        + alt.Chart(frame)
        .mark_point(filled=True, size=55, opacity=1)
        .encode(
            x=x,
            y=y,
            color=level_color(),
            tooltip=[alt.Tooltip("day:Q", title="Day", format="+d"), *storm_tooltip()],
        )
    ).properties(width="container", height=320)


def storm_impact_chart(impact: pd.DataFrame) -> alt.LayerChart:
    """Factor with its 95% range per altitude band and storm level."""
    frame = impact[impact.storm_level.isin(LEVELS)].copy()
    frame["band"] = frame.band_km.map(band_name)
    base = alt.Chart(frame).encode(
        y=alt.Y("band:N", title=None, sort=None, scale=alt.Scale(paddingInner=0.25)),
        yOffset=alt.YOffset("storm_level:N", sort=LEVELS, scale=alt.Scale(domain=LEVELS)),
        color=level_color(),
        tooltip=[alt.Tooltip("band:N", title="Altitude"), *storm_tooltip()],
    )
    x = alt.X(
        "factor:Q",
        title=TIMES_AS_FAST,
        scale=alt.Scale(zero=False),
        axis=alt.Axis(format=".1f", tickMinStep=0.2, tickCount=6),
    )
    one = alt.Chart(pd.DataFrame({"factor": [1]})).mark_rule(color=MUTED, strokeDash=[4, 4])
    return (
        one.encode(x=x)
        + base.mark_rule(strokeWidth=2).encode(
            x=alt.X("factor_low:Q", title=TIMES_AS_FAST), x2="factor_high:Q"
        )
        + base.mark_point(filled=True, size=70, opacity=1).encode(x=x)
    ).properties(width="container", height=alt.Step(18))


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
