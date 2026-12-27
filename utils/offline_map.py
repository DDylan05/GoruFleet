"""Coordinate maps rendered locally without tile or routing services."""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

COLORS = {
    "공급부족": "#d55753",
    "적정": "#447db8",
    "공급과잉": "#dea132",
    "수거": "#447db8",
    "배치": "#269b83",
    "공급": "#447db8",
    "수요": "#269b83",
}


def coordinate_map(points, key, *, status, paths=(), selected=None):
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
            customdata=group[["id", "name"]],
            marker=dict(
                color=COLORS.get(label, "#8995a0"),
                size=[16 if i == selected else 10 for i in group["id"]],
            ),
            hovertemplate="%{customdata[0]} %{customdata[1]}<extra>%{fullData.name}</extra>",
        )
    fig.update_layout(
        height=500,
        dragmode="pan",
        clickmode="event+select",
        margin=dict(l=5, r=5, t=30, b=20),
        legend=dict(orientation="h", y=1.03),
        xaxis_title="경도",
        yaxis_title="위도",
    )
    fig.update_yaxes(scaleanchor="x", scaleratio=1.26)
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
