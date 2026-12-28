"""Coordinate maps rendered locally without tile or routing services."""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

COLORS = {
    "공급부족": "#DC5050",
    "적정": "#447db8",
    "공급과잉": "#C99B22",
    "수거": "#447db8",
    "배치": "#269b83",
    "공급": "#447db8",
    "수요": "#269b83",
}


def coordinate_map(points, key, *, status, paths=(), selected=None, height=510, bounds=None,
                   hover_fields=(), hover_template=None):
    fig = go.Figure()
    if status not in points:
        points = points.assign(**{status: "재고 미확인"})
    for path in paths:
        fig.add_scatter(
            x=path["경도"],
            y=path["위도"],
            mode="lines",
            line=dict(color="#7f98ab", width=2),
            hoverinfo="skip",
            showlegend=False,
        )
    for label, group in points.groupby(points[status].fillna("재고 미확인")):
        fig.add_scatter(
            x=group["경도"],
            y=group["위도"],
            mode="markers",
            name=str(label),
            customdata=group[["id", "name", *hover_fields]],
            marker=dict(
                color=COLORS.get(label, "#8995a0"),
                size=[16 if i == selected else 10 for i in group["id"]],
            ),
            hovertemplate=hover_template or "%{customdata[0]} %{customdata[1]}<extra>%{fullData.name}</extra>",
        )
    fig.update_layout(
        height=height,
        uirevision=key,
        dragmode="pan",
        clickmode="event+select",
        margin=dict(l=5, r=5, t=30, b=20),
        legend=dict(orientation="h", x=1, xanchor="right", y=1, bgcolor="rgba(255,255,255,.9)", font=dict(color="#222")),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
    )
    fig.update_yaxes(scaleanchor="x", scaleratio=1.26)
    if bounds:
        south, west, north, east = bounds
        lat_padding = max((north - south) * .12, .001)
        lon_padding = max((east - west) * .12, .001)
        fig.update_xaxes(range=[west - lon_padding, east + lon_padding])
        fig.update_yaxes(range=[south - lat_padding, north + lat_padding])
    result = st.plotly_chart(
        fig,
        key=key,
        on_select="rerun",
        selection_mode="points",
        config={"displayModeBar": False},
    )
    for point in reversed(result.selection.points):
        if point.get("customdata"):
            return point["customdata"][0]
    return None



def station_map(markers, key, *, selected=None):
    points = pd.DataFrame(markers).rename(columns={"lat": "위도", "lng": "경도"})
    for column in ("stock", "lower", "upper", "shortage", "surplus"):
        points[column] = points[column].map(lambda value: f"{value:g}대" if pd.notna(value) else "미확인")
    return coordinate_map(
        points, key, status="status", selected=selected,
        hover_fields=("stock_label", "stock", "lower", "upper", "shortage", "surplus"),
        hover_template=(
            "<b>%{customdata[0]} %{customdata[1]}</b><br>"
            "%{customdata[2]}: %{customdata[3]}<br>"
            "적정 재고: %{customdata[4]} ~ %{customdata[5]}<br>"
            "부족량: %{customdata[6]} · 초과량: %{customdata[7]}<extra>%{fullData.name}</extra>"
        ),
    )


def promotion_map(plan, stations):
    locations = stations.rename(columns={"대여소_ID": "id", "대여소명": "name"}).set_index(
        "id", drop=False
    )
    points = []
    paths = []
    for source, target in plan[["공급정류소", "수요정류소"]].itertuples(index=False, name=None):
        if source in locations.index and target in locations.index:
            pair = locations.loc[[source, target]].assign(역할=["공급", "수요"])
            paths.append(pair)
            points.append(pair)
    if points:
        coordinate_map(
            pd.concat(points).drop_duplicates(["id", "역할"]),
            "promotion_coordinates",
            status="역할",
            paths=paths,
        )
