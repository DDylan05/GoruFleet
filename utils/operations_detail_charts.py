"""Shared presentation for the 1.0 and live operations detail pages."""

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st


USAGE_ACTUAL_COLORS = {"대여": "#E45756", "반납": "#2563EB"}
USAGE_ACTUAL_OPACITY = 0.72
USAGE_PREDICTION_COLOR = "#D97706"

def usage_comparison_figure(hourly: pd.DataFrame, reference_hour: int, *, live: bool = False):
    observed = hourly["기준_시간대"] < int(reference_hour)
    hours = [f"{int(hour):02d}:00" for hour in hourly["기준_시간대"]]
    actual_rentals = hourly["실제대여"].where(observed)
    actual_returns = hourly["실제반납"].where(observed)

    figure = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.15,
        subplot_titles=("시간대별 대여량", "시간대별 반납량"),
    )

    figure.add_trace(go.Bar(
        x=hours, y=actual_rentals, name="실제 대여량" if live else "실제 이용량",
        marker=dict(color=USAGE_ACTUAL_COLORS["대여"], opacity=USAGE_ACTUAL_OPACITY),
        legendgroup="actual", showlegend=True, legendrank=10,
        hovertemplate="실제 대여: %{y:,.0f}대<extra></extra>",
    ), row=1, col=1)
    figure.add_trace(go.Scatter(
        x=hours, y=hourly["예측대여"], name="모델 예측량",
        mode="lines+markers", line=dict(color=USAGE_PREDICTION_COLOR, width=2.5, dash="dash"),
        marker=dict(size=5), legendgroup="prediction", showlegend=True, legendrank=30 if live else 20,
        hovertemplate="모델 예측 대여량: %{y:," + (".0f" if live else ".1f") + "}대<extra></extra>",
    ), row=1, col=1)
    figure.add_trace(go.Bar(
        x=hours, y=actual_returns, name="실제 반납량" if live else "실제 이용량",
        marker=dict(color=USAGE_ACTUAL_COLORS["반납"], opacity=USAGE_ACTUAL_OPACITY),
        legendgroup="actual_return" if live else "actual", showlegend=live, legendrank=20,
        hovertemplate="실제 반납: %{y:,.0f}대<extra></extra>",
    ), row=2, col=1)
    figure.add_trace(go.Scatter(
        x=hours, y=hourly["예측반납"], name="모델 예측량",
        mode="lines+markers", line=dict(color=USAGE_PREDICTION_COLOR, width=2.5, dash="dash"),
        marker=dict(size=5), legendgroup="prediction", showlegend=False,
        hovertemplate="모델 예측 반납량: %{y:," + (".0f" if live else ".1f") + "}대<extra></extra>",
    ), row=2, col=1)

    reference_color = "#0F766E"
    for row in (1, 2):
        figure.add_vline(
            x=f"{int(reference_hour):02d}:00",
            line_dash="dot",
            line_color=reference_color,
            line_width=2,
            row=row,
            col=1,
        )

    figure.add_trace(go.Scatter(
        x=[None], y=[None], name="기준시각", mode="lines",
        line=dict(color=reference_color, width=2, dash="dot"),
        showlegend=True, hoverinfo="skip",
    ), row=1, col=1)

    tick_hours = [f"{hour:02d}:00" for hour in range(0, 24, 2)]
    figure.update_layout(
        height=560,
        margin=dict(l=8, r=12, t=70, b=8),
        barmode="group",
        hovermode="x unified",
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.06,
            xanchor="right",
            x=1,
        ),
    )
    figure.update_yaxes(title_text="대여량(대)", rangemode="tozero", row=1, col=1)
    figure.update_yaxes(title_text="반납량(대)", rangemode="tozero", row=2, col=1)
    for row in (1, 2):
        figure.update_xaxes(
            title_text="",
            type="category",
            tickmode="array",
            tickvals=tick_hours,
            ticktext=tick_hours,
            showticklabels=True,
            row=row,
            col=1,
        )
    if live:
        figure.update_xaxes(categoryorder="array", categoryarray=[f"{h:02d}:00" for h in range(24)], range=[-0.5, 23.5])
        figure.update_yaxes(tickformat=",.0f")
    return figure


def format_time_axis(figure) -> None:
    """Plotly의 시간축을 HH:MM으로 표시한다."""
    figure.update_xaxes(tickformat="%H:%M", hoverformat="%H:%M", dtick=7200000)


def render_recent_usage_comparison(
    actual_rental,
    predicted_rental,
    actual_return,
    predicted_return,
    *,
    integer_counts: bool = False,
) -> None:
    """최근 대여·반납 실제 이용량과 모델 예측량을 표로 비교한다."""
    values = [actual_rental, predicted_rental, actual_return, predicted_return]
    numeric_values = [
        pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
        for value in values
    ]
    if not integer_counts and any(pd.isna(value) for value in numeric_values):
        st.info("최근 이용량 비교 데이터를 확인할 수 없습니다.")
        return

    rental_actual, rental_predicted, return_actual, return_predicted = numeric_values

    rows = []
    for label, actual, predicted in [
        ("대여량", rental_actual, rental_predicted),
        ("반납량", return_actual, return_predicted),
    ]:
        change_amount = actual - predicted
        change_rate = (
            f"{change_amount / predicted * 100:+.1f}%"
            if pd.notna(change_amount) and pd.notna(predicted) and predicted > 0 else "—"
        )
        rows.append({
            "구분": label,
            "실제 이용량(대)": f"{actual:,.0f}" if pd.notna(actual) else "미확인",
            "모델 예측량(대)": (f"{predicted:,.0f}" if integer_counts else f"{predicted:,.1f}") if pd.notna(predicted) else "미확인",
            "변화량(대)": (f"{change_amount:+,.0f}" if integer_counts else f"{change_amount:+,.1f}")
            if pd.notna(change_amount) else "미확인",
            "예측 대비 변화율(%)": change_rate,
        })

    comparison_table = pd.DataFrame(rows)
    st.dataframe(
        comparison_table,
        hide_index=True,
        use_container_width=True,
        height=115,
    )
    st.markdown('<div style="height:8px;"></div>', unsafe_allow_html=True)


def live_stock_figure(day, hour, observations, projected, evidence):
    """Keep real timestamps and plot each valid band for its own full hour."""
    hours = pd.date_range(day, periods=24, freq="h")
    figure = go.Figure()
    valid = evidence[["하한재고", "상한재고"]].dropna()
    if not valid.empty:
        figure.add_bar(
            x=hours[valid.index] + pd.Timedelta(minutes=30), width=3600000,
            base=valid["하한재고"], y=valid["상한재고"] - valid["하한재고"],
            customdata=[[f"{h:02d}:00", low, high] for h, low, high in valid.itertuples()],
            name="적정 재고 범위", marker_color="rgba(76,175,125,.22)", marker_line_width=0,
            hovertemplate="%{customdata[0]}<br>적정 하한 %{customdata[1]}대<br>적정 상한 %{customdata[2]}대<extra></extra>",
        )
    if not projected.empty:
        ends = projected.set_index("기준_시간대")["예상종료재고"].reindex(range(24))
        figure.add_scatter(x=hours + pd.Timedelta(hours=1), y=ends, name="예상 종료 재고",
                           mode="lines+markers", connectgaps=False, line=dict(color="#2878A5", width=3),
                           marker_size=7, cliponaxis=False,
                           hovertemplate="%{x|%H:%M}<br>예상 종료 재고 %{y:,.0f}대<extra></extra>")
    if not observations.empty:
        actual = observations.sort_values("기준시각").assign(hour=observations["기준시각"].dt.hour)
        actual = actual.drop_duplicates("hour", keep="last").set_index("hour").reindex(range(24))
        times = actual["기준시각"].fillna(pd.Series(hours))
        figure.add_scatter(x=times, y=actual["현재재고"], name="실제 관측 재고", connectgaps=False,
                           mode="lines+markers", line=dict(color="#269B83", width=3), marker_size=8, cliponaxis=False,
                           hovertemplate="%{x|%H:%M}<br>실제 관측 재고 %{y:,.0f}대<extra></extra>")
    if hour is not None:
        figure.add_vrect(x0=hours[hour], x1=hours[hour] + pd.Timedelta(hours=1),
                         fillcolor="#0F766E", opacity=.14, line_width=0, layer="below")
    figure.update_layout(height=380, margin=dict(l=10, r=15, t=25, b=10), hovermode="closest",
                         legend=dict(orientation="h", x=1, xanchor="right", y=1.04, yanchor="bottom"), xaxis_title="시간", yaxis_title="자전거 수")
    figure.update_xaxes(type="date", range=[day, day + pd.Timedelta(days=1)], tickmode="array",
                        tickvals=hours, tickformat="%H:%M")
    figure.update_yaxes(tickformat=",.0f", rangemode="tozero")
    return figure


def stock_trend_figure(stock_trend: pd.DataFrame, *, observed_at=None, observed_stock=None):
    fig_stock = go.Figure()

    valid_bounds = stock_trend["하한재고"].notna() & stock_trend["상한재고"].notna()
    if valid_bounds.any():
        fig_stock.add_trace(go.Scatter(
            x=stock_trend["시간"], y=stock_trend["하한재고"],
            mode="lines", line=dict(width=0), showlegend=False,
            hoverinfo="skip", connectgaps=False
        ))
        fig_stock.add_trace(go.Scatter(
            x=stock_trend["시간"], y=stock_trend["상한재고"],
            mode="lines", line=dict(width=0), fill="tonexty",
            fillcolor="rgba(76, 175, 125, 0.20)",
            name="적정 재고 범위", hoverinfo="skip", connectgaps=False
        ))

    stock_hover = stock_trend[["하한재고", "상한재고"]].apply(
        lambda row: [
            f"{row['하한재고']:,.0f}" if pd.notna(row["하한재고"]) else "정보 없음",
            f"{row['상한재고']:,.0f}" if pd.notna(row["상한재고"]) else "정보 없음"
        ], axis=1
    ).tolist()
    fig_stock.add_trace(go.Scatter(
        x=stock_trend["시간"], y=stock_trend["종료재고"],
        mode="lines+markers", name="예상 종료 재고",
        line=dict(color="#2878A5", width=3), marker=dict(size=7),
        customdata=stock_hover,
        hovertemplate=(
            "%{x|%H:%M}<br>예상 종료 재고: %{y:,.1f}대<br>"
            "적정 하한: %{customdata[0]}대<br>적정 상한: %{customdata[1]}대"
            "<extra></extra>"
        )
    ))
    fig_stock.update_layout(
        height=360, margin=dict(l=10, r=10, t=20, b=10),
        xaxis_title="시간", yaxis_title="자전거 수",
        legend_title="", hovermode="x unified"
    )
    format_time_axis(fig_stock)
    if pd.notna(observed_at) and pd.notna(observed_stock):
        fig_stock.add_scatter(x=[observed_at], y=[observed_stock], name="최신 관측 재고",
                              mode="markers", marker={"size": 10, "color": "#269B83"})
    return fig_stock
