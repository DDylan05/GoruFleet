"""Read and compare operating days without changing the current live analysis."""
from datetime import datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from utils.public_snapshot import public_mode

from utils.live_dashboard_data import read_dashboard_window
from utils.live_data_probe import KST
from utils.live_operations import LiveOperationsError, load_neon_database_url
from utils.live_analysis import load_operating_stations
from utils.live_display_history import observed_station_status
from utils.live_views import (
    STATUS_KPI_COLORS, TOP_LEGEND, analysis_for, analysis_records, format_count, format_time, get_live_store,
    live_ai_context, plot_chart, show_status_kpi_card, station_label,
)
from utils.operations_assistant import render_operations_assistant
from utils.page_header import render_page_title


@st.cache_data(ttl=300, show_spinner=False)
def history_window(database_url, start, end):
    return read_dashboard_window(database_url, start, end)


def build_history_table(data, dates, station_id, hours):
    events, slots = data["events"], data["slots"]
    if station_id is not None:
        events = events.loc[events["station_id"].eq(station_id)]
    stock = data["stock"].assign(day=data["stock"]["observed_at"].dt.date)
    stock = stock.loc[stock["observed_at"].dt.hour.eq(stock["day"].map(hours))]
    slots = slots.loc[slots["hour"].eq(slots["day"].map(hours))]
    latest_times = stock.groupby("day")["observed_at"].transform("max")
    stock = stock.loc[stock["observed_at"].eq(latest_times)]
    if station_id is not None:
        stock = stock.loc[stock["station_id"].eq(station_id)]
    summary = pd.DataFrame(index=pd.Index(dates, name="운영 기준일"))
    summary["기준 시간대"] = [f"{hours[day]:02d}:00" for day in dates]
    totals = events.loc[events["hour"].eq(events["day"].map(hours))].groupby("day")[["rent", "return"]].sum(min_count=1)
    summary = summary.join(totals.rename(columns={"rent": "실제 대여", "return": "실제 반납"}))
    summary["수집 시간대"] = slots.groupby("day")["hour"].nunique().reindex(summary.index).fillna(0).astype(int)
    summary["최신 관측 재고"] = stock.groupby("day")["bike_count"].sum(min_count=1)
    summary["재고 관측 시각"] = stock.groupby("day")["observed_at"].max().map(format_time)
    return summary.reset_index(), events


def historical_states(records, key, latest, station):
    if key not in records:
        return pd.Series(dtype="string")
    try:
        analysis = analysis_for(records, key, latest)
    except (OSError, KeyError, ValueError):
        return pd.Series(dtype="string")
    stock = analysis.latest_stock.rename(columns={"station_id": "대여소_ID", "bike_count": "현재재고"})
    if station is not None:
        stock = stock.loc[stock["대여소_ID"].eq(station)]
    bounds = analysis.reference_rows.reindex(columns=["대여소_ID", "기준_시간대", "하한재고", "상한재고"])
    actual = observed_station_status(stock.assign(기준_시간대=key[1]), bounds)
    return actual.set_index("대여소_ID")["운영상태"]


def render_history():
    st.markdown("<style>.st-key-history_heading h1 {font-size:clamp(1.3rem,2.2vw,2.5rem)!important;white-space:nowrap}</style>", unsafe_allow_html=True)
    title, primary, first_time, comparison, second_time, station_filter = st.columns(
        [2.25, 1.12, .85, 1.12, .85, 1.7], vertical_alignment="center", gap="small",
    )
    with title.container(key="history_heading"):
        render_page_title("운영 이력 분석")
    now = datetime.now(KST)
    if public_mode():
        from utils.public_snapshot import manifest, table
        now = pd.Timestamp(manifest()["prepared_at"])
    dates = [now.date() - timedelta(days=offset) for offset in range(7)]
    try:
        if public_mode():
            data = {"events":table("history_events"),"slots":table("history_slots"),"stock":table("stock_history")}
        else:
            data = history_window(load_neon_database_url(), dates[-1], dates[0])
    except LiveOperationsError:
        st.warning("운영 이력을 읽으려면 Neon 연결 설정을 확인해 주세요.")
        render_operations_assistant("live_history", context={"데이터 범위": "운영 이력 · 미조회"})
        return
    except Exception:
        st.warning("최근 7일 운영 이력을 읽지 못했습니다.")
        render_operations_assistant("live_history", context={"데이터 범위": "운영 이력 · 미조회"})
        return

    dates_with_events = set(data["events"]["day"]) | set(data["slots"]["day"])
    if public_mode():
        available_days = dates_with_events | set(data["stock"]["observed_at"].dt.date)
        dates = [day for day in dates if day in available_days]
        if len(dates) < 2:
            st.info("날짜 비교에 필요한 이틀 이상의 저장 이력이 없습니다.")
            return
    default = next((date for date in dates if date in dates_with_events), dates[0])
    selected = primary.selectbox("조회일", dates, index=dates.index(default), key="history_primary_day")
    compare_options = [date for date in dates if date != selected]
    compare_default = next((index for index, date in enumerate(compare_options) if date in dates_with_events), 0)
    compare = comparison.selectbox("비교일", compare_options, index=compare_default, key="history_compare_day")
    stock_ids = data["stock"].loc[data["stock"]["observed_at"].dt.date.isin(dates), "station_id"]
    ids = sorted(set(data["events"]["station_id"]) | set(stock_ids))
    stations = table("stations") if public_mode() else load_operating_stations()
    labels = stations.set_index("대여소_ID")["대여소명"].to_dict()
    station = station_filter.selectbox("정류소", [None, *ids],
                                       format_func=lambda value: station_label(value, labels) if value else "강서구 전체",
                                       key="history_station")
    available = data["events"].loc[data["events"]["day"].eq(selected), "hour"]
    default_hour = int(available.max()) if not available.empty else now.hour
    hours = list(range(24))
    def stored_hours(day):
        if not public_mode():
            return hours
        stock = data["stock"]["observed_at"]
        observed = stock.loc[stock.dt.date.eq(day)].dt.hour
        events = data["events"].loc[data["events"]["day"].eq(day),"hour"]
        slots = data["slots"].loc[data["slots"]["day"].eq(day),"hour"]
        return sorted(set(observed) | set(events) | set(slots))
    first_hours, second_hours = stored_hours(selected), stored_hours(compare)
    first = first_time.selectbox("조회 시간대", first_hours, index=first_hours.index(default_hour) if default_hour in first_hours else len(first_hours)-1, format_func=lambda h: f"{h:02d}:00",
                                 key="history_primary_hour")
    second = second_time.selectbox("비교 시간대", second_hours, index=second_hours.index(default_hour) if default_hour in second_hours else len(second_hours)-1, format_func=lambda h: f"{h:02d}:00",
                                   key="history_compare_hour")
    selected_hours = {day: second if day == compare else first for day in dates}
    summary, events = build_history_table(data, dates, station, selected_hours)
    row = summary.set_index("운영 기준일").loc[selected]
    other = summary.set_index("운영 기준일").loc[compare]
    view = get_live_store().get(now)
    records, _ = analysis_records(view.analysis)
    first_states = historical_states(records, (selected, first), view.analysis, station)
    second_states = historical_states(records, (compare, second), view.analysis, station)
    comparable = first_states.index.intersection(second_states.index)
    counts = [
        (label, first_states.loc[comparable].eq(state).sum(), second_states.loc[comparable].eq(state).sum(), "개")
        if len(comparable) else (label, None, None, "개")
        for label, state in (("공급 부족 정류소 수", "공급부족"), ("공급 과잉 정류소 수", "공급과잉"))
    ]
    for card, (label, actual, comparison_value, unit), color in zip(st.columns(4, gap="medium"), [
        ("실제 대여량", row["실제 대여"], other["실제 대여"], "건"),
        ("실제 반납량", row["실제 반납"], other["실제 반납"], "건"), *counts,
    ], STATUS_KPI_COLORS, strict=True):
        difference = f"{actual - comparison_value:+,.0f}{unit}" if pd.notna(actual) and pd.notna(comparison_value) else "미확인"
        with card:
            show_status_kpi_card(f"{label} 차이", difference, color)
        card.caption(f"조회일 {format_count(actual, unit)} · 비교일 {format_count(comparison_value, unit)}")
    context = live_ai_context(view.analysis, view.message)
    context["선택 이력"] = {"정류소": station or "강서구 전체", "조회일": str(selected), "비교일": str(compare),
                            "조회 실적": row.to_dict(), "비교 실적": other.to_dict()}
    render_operations_assistant("live_history", context=context)
    st.subheader("시간대별 실적 비교")
    by_date = {day: events.loc[events["day"].eq(day)].groupby("hour")[["rent", "return"]].sum(min_count=1).reindex(range(24))
               for day in (selected, compare)}
    peak = pd.concat(by_date.values()).max().max()
    shared_scale = [0, max(1, float(peak) * 1.1)] if pd.notna(peak) else [0, 1]
    hours = pd.date_range("2000-01-01", periods=24, freq="h")
    for area, (field, label, colors) in zip(st.columns(2),
            (("rent", "대여", ("#447DB8", "#E68A32")), ("return", "반납", ("#269B83", "#E56D63"))), strict=True):
        chart = go.Figure()
        for day, role, color in zip((selected, compare), ("조회일", "비교일"), colors, strict=True):
            if first != second or day == selected:
                chart.add_vline(x=hours[selected_hours[day]], line_color=color if first != second else "#64748B",
                                line_width=2, line_dash="dot")
            observed = by_date[day][field]
            chart.add_scatter(
                x=hours, y=observed, name=f"{role} {day:%m-%d}", showlegend=True,
                line={"color": color, "dash": "solid"}, mode="lines+markers", connectgaps=False,
                hovertemplate="%{y:,.0f}건",
                visible=True if observed.notna().any() else "legendonly",
            )
        if not any(trace.visible is True for trace in chart.data):
            area.info(f"선택한 두 날짜의 {label} 실적을 확인하지 못했습니다.")
        chart.update_layout(
            title=f"실제 {label}", hovermode="x unified", height=355, showlegend=True,
            xaxis={"title": "시간대", "type": "date", "range": [hours[0] - pd.Timedelta(minutes=30), hours[-1] + pd.Timedelta(minutes=30)],
                   "tickvals": hours[::3], "tickformat": "%H:%M", "hoverformat": "%H:%M"},
            yaxis={"title": "이용 건수", "range": shared_scale, "tickformat": "d"},
            legend=TOP_LEGEND,
        )
        plot_chart(chart, area=area, key=f"live_history_comparison_{field}")
    st.subheader("최근 7일 운영 기록")
    st.dataframe(summary.drop(columns="재고 관측 시각"), hide_index=True)


render_history()
