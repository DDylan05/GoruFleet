"""Shared promotion settings and presentation helpers."""
from html import escape

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

MILEAGE_COLOR = "#C13838"

STAGE_COLORS = {1: "#447DB8", 2: "#E3A23B", 3: "#269B83"}


def format_stage_rule(rule: dict) -> str:
    """단계별 공급·수요 우선구간을 화면 표시용 문자열로 변환한다."""
    return (
        f"공급 1~{int(rule['max_source_band'])}구간 / "
        f"수요 {int(rule['min_target_band'])}~10구간"
    )


def build_promotion_settings_display(
    default_settings: dict,
    applied_settings: dict,
) -> pd.DataFrame:
    """기본값과 실제 적용값을 비교하는 화면용 표를 만든다."""
    rows = []

    def add_row(label: str, default_value: str, applied_value: str) -> None:
        rows.append({
            "설정 항목": label,
            "기본값": default_value,
            "적용값": applied_value,
        })

    for stage in (1, 2, 3):
        default_rates = default_settings["participation_rates"]
        applied_rates = applied_settings["participation_rates"]
        default_rate = default_rates.get(stage, default_rates.get(str(stage)))
        applied_rate = applied_rates.get(stage, applied_rates.get(str(stage)))
        add_row(
            f"{stage}단계 참여율",
            f"{float(default_rate) * 100:g}%",
            f"{float(applied_rate) * 100:g}%",
        )

        default_rules = default_settings["stage_rules"]
        applied_rules = applied_settings["stage_rules"]
        default_rule = default_rules.get(stage, default_rules.get(str(stage)))
        applied_rule = applied_rules.get(stage, applied_rules.get(str(stage)))
        add_row(
            f"{stage}단계 대상 우선구간",
            format_stage_rule(default_rule),
            format_stage_rule(applied_rule),
        )

    for key, label in (
        ("min_distance_km", "최소 이동 거리"),
        ("max_distance_km", "최대 이동 거리"),
    ):
        add_row(
            label,
            f"{float(default_settings[key]):g}km",
            f"{float(applied_settings[key]):g}km",
        )

    def format_bonus(settings: dict, first_tier: bool) -> str:
        min_distance = float(settings["min_distance_km"])
        threshold = float(settings["bonus_distance_threshold_km"])
        max_distance = float(settings["max_distance_km"])

        if first_tier:
            distance_range = f"{min_distance:g}km 이상 ~ {threshold:g}km 미만"
            points = int(settings["bonus_mileage_1_points"])
        else:
            distance_range = f"{threshold:g}km 이상 ~ {max_distance:g}km 이하"
            points = int(settings["bonus_mileage_2_points"])

        return f"{distance_range}: {points:,}P"

    add_row(
        "기본 마일리지",
        f"{int(default_settings['base_mileage_points']):,}P",
        f"{int(applied_settings['base_mileage_points']):,}P",
    )
    add_row(
        "거리별 추가 보상 1",
        format_bonus(default_settings, True),
        format_bonus(applied_settings, True),
    )
    add_row(
        "거리별 추가 보상 2",
        format_bonus(default_settings, False),
        format_bonus(applied_settings, False),
    )
    add_row(
        "마일리지 원화 환산",
        f"{float(default_settings['point_value_krw']):g}원/P",
        f"{float(applied_settings['point_value_krw']):g}원/P",
    )

    return pd.DataFrame(rows)


def show_promotion_kpi_card(label: str, value: str, accent_color: str) -> None:
    st.markdown(f"""
    <div style="
        background: var(--secondary-background-color);
        color: var(--text-color);
        border: 1px solid rgba(128,128,128,0.25);
        border-top: 4px solid {accent_color};
        border-radius: 8px;
        padding: 14px 12px;
        min-height: 105px;
        box-sizing: border-box;
    ">
        <div style="font-size: 0.85rem; opacity: 0.7; margin-bottom: 12px;">
            {escape(label)}
        </div>
        <div style="font-size: 1.5rem; font-weight: 700; color: {accent_color};">
            {escape(value)}
        </div>
    </div>
    """, unsafe_allow_html=True)


def scenario_metrics(response):
    moves = response["promotion"]
    result = response["relocation_input"]
    metrics = {"기대 이동량": moves["기대이동량"].sum(), "예상 마일리지 비용": moves["기대마일리지_원"].sum()}
    for column in ("부족량", "초과량"):
        before, after = result[[f"{column}_조치전", f"{column}_조치후"]].sum(min_count=1)
        metrics[f"모의 {column} 감소율"] = 100 * (before - after) / before if pd.notna(before) and before > 0 else float("nan")
    return metrics


def stage_figures(metrics):
    labels = [f"프로모션 {stage}단계" for stage in metrics.index]
    movement = make_subplots(specs=[[{"secondary_y": True}]])
    movement.add_bar(x=labels, y=metrics["기대 이동량"], name="기대 이동량",
                     marker_color=[STAGE_COLORS[stage] for stage in metrics.index],
                     texttemplate="%{y:,.1f}대", textposition="inside", insidetextanchor="start",
                     hovertemplate="기대 이동량: %{y:,.1f}대<extra></extra>", secondary_y=False)
    movement.add_scatter(x=labels, y=metrics["예상 마일리지 비용"], name="예상 마일리지 비용",
                         mode="lines+markers", line={"color": MILEAGE_COLOR, "width": 3},
                         hovertemplate="예상 마일리지 비용: %{y:,.0f}원<extra></extra>", secondary_y=True)
    movement.update_yaxes(title_text="기대 이동량(대)", rangemode="tozero", secondary_y=False)
    movement.update_yaxes(title_text="예상 마일리지 비용(원)", rangemode="tozero", showgrid=False, secondary_y=True)
    colors = {"모의 부족량 감소율": "#E45756", "모의 초과량 감소율": "#2878A5"}
    values = metrics[list(colors)]
    low = min(0, values.min().min())
    high = max(0, values.max().max())
    span = high - low or 1
    effect = go.Figure()
    for name, color in colors.items():
        positions = ["outside" if pd.notna(value) and abs(value) < span * .12 else "inside"
                     for value in metrics[name]]
        effect.add_bar(x=labels, y=metrics[name], name=name, marker_color=color, texttemplate="%{y:.2f}%",
                       textposition=positions, insidetextanchor="middle", cliponaxis=False,
                       hovertemplate=f"{name}: %{{y:.2f}}%<extra></extra>")
    movement.update_layout(uniformtext=dict(minsize=11, mode="hide"))
    effect.update_layout(barmode="group", bargroupgap=.14)
    effect.update_yaxes(title_text="모의 기준 대비 감소율", ticksuffix="%",
                        range=[low - span * .12 if low < 0 else 0, high + span * .16])
    for figure in (movement, effect):
        figure.update_layout(height=380, hovermode="closest", margin={"l": 12, "r": 18, "t": 80, "b": 12},
                             legend=dict(orientation="h", x=1, xanchor="right", y=1.05, yanchor="bottom"))
    return movement, effect


def movement_figures(plans, settings):
    labels = [f"프로모션 {stage}단계" for stage in plans]
    low, threshold, high = (settings[key] for key in ("min_distance_km", "bonus_distance_threshold_km", "max_distance_km"))
    expected = [plan["기대이동량"].sum() for plan in plans.values()]
    sizes = [len(plan) for plan in plans.values()]
    distributions = go.Figure()
    band_totals = [
        [plan.loc[plan["직선거리_km"].ge(low) & plan["직선거리_km"].lt(threshold), "기대이동량"].sum() for plan in plans.values()],
        [plan.loc[plan["직선거리_km"].between(threshold, high), "기대이동량"].sum() for plan in plans.values()],
    ]
    totals = [first + second for first, second in zip(*band_totals, strict=True)]
    for index, (start, end, color) in enumerate(((low, threshold, "#447DB8"), (threshold, high, "#E3A23B")), start=1):
        amounts = band_totals[index - 1]
        bonus = settings[f"bonus_mileage_{index}_points"]
        distributions.add_bar(x=labels, y=[100 * amount / total if total else None for amount, total in zip(amounts, totals, strict=True)],
                              name=f"{start:g}~{end:g}km (추가 {bonus:,}P)", customdata=amounts, marker_color=color,
                              texttemplate="%{y:.1f}%", textposition="inside",
                              hovertemplate="구성비 %{y:.1f}%<br>기대 이동량 %{customdata:,.1f}대<extra>%{fullData.name}</extra>")
    distributions.update_layout(barmode="stack", legend_title_text="거리·추가 보상 구간")
    distributions.update_yaxes(title_text="기대 이동량 구성비", range=[0, 100], ticksuffix="%")
    connections = go.Figure(go.Bar(
        x=labels, y=[amount / size if size else None for amount, size in zip(expected, sizes, strict=True)],
        marker_color=[STAGE_COLORS[stage] for stage in plans], customdata=list(zip(expected, sizes, strict=True)),
        texttemplate="%{y:.2f}대", textposition="inside",
        hovertemplate="연결당 기대 이동량 %{y:.2f}대<br>전체 기대 이동량 %{customdata[0]:,.1f}대<br>연결 %{customdata[1]:,}건<extra></extra>",
    ))
    connections.update_yaxes(title_text="연결 1건당 기대 이동량(대)", rangemode="tozero")
    for figure in (distributions, connections):
        figure.update_layout(height=380, uniformtext=dict(minsize=11, mode="hide"), margin={"l": 12, "r": 18, "t": 80, "b": 12}, legend=dict(orientation="h", x=1, xanchor="right", y=1.05, yanchor="bottom"))
    return distributions, connections
