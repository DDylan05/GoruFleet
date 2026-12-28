"""Main live operating dashboard for Gangseo."""
from datetime import datetime, timedelta

import pandas as pd
import streamlit as st
from utils.public_snapshot import public_mode

from utils.live_views import baseline_for, eligible_forecasts
from utils.daily_forecast import recent_pairs, paired_totals
from utils.live_analysis import REFRESH_SECONDS, load_operating_stations
from utils.live_data_probe import KST
from utils.kakao_station_map import render_priority_station_list
from utils.live_views import (
    daily_demand_chart_data, dashboard_rolling_forecast, format_count, load_current_aws_weather, render_imbalance_map,
    plot_chart, render_live_header, station_display_name, station_label, usage_figure, observed_weather_figures, render_status_cards, with_station_names,
)
from utils.operations_detail_charts import render_recent_usage_comparison


SELECTED_STATION = "live_dashboard_selected_station"
MAP_RESET = "live_dashboard_map_reset"
SELECTION_REVISION = "live_dashboard_selection_revision"
CHART_TITLE = "시간대별 이용 실적 및 예측"


def observed_weather_for_chart(analysis):
    weather = pd.DataFrame() if analysis is None else analysis.observed_weather
    if public_mode():
        return weather
    if analysis is not None and getattr(analysis, "publication", None) is not None:
        return weather
    fields = ["기온", "강수량", "풍속", "습도"]
    usable = weather if weather.empty else weather.dropna(subset=fields, how="all")
    reference = (datetime.now(KST) - timedelta(minutes=15)).replace(minute=0, second=0, microsecond=0)
    if not usable.empty and usable["observed_at"].max() >= reference:
        return weather
    aws = load_current_aws_weather(reference)
    if aws is None or all(pd.isna(value) for value in (aws.temperature_c, aws.precipitation.value, aws.humidity_pct, aws.wind_m_s)):
        return weather
    chart_observation = pd.DataFrame([{"observed_at": aws.target_at, "rain_start_at": aws.rain_start_at,
                                       "기온": aws.temperature_c, "강수량": aws.precipitation.value,
                                       "습도": aws.humidity_pct, "풍속": aws.wind_m_s}])
    return pd.concat([weather, chart_observation], ignore_index=True)


def priority_items(rows):
    items = []
    for status, rank, count in (
        ("공급부족", "부족우선순위", "부족량"), ("공급과잉", "초과우선순위", "초과량"),
    ):
        subset = rows.loc[rows["운영상태"].eq(status) & rows[rank].notna() & rows["관측재고"].notna()]
        subset = subset.sort_values([rank, "대여소_ID"]).head(10)
        for row in subset.to_dict("records"):
            items.append({"id": row["대여소_ID"], "name": station_display_name(row["대여소_ID"], row["대여소명"]),
                          "rank": int(row[rank]), "reason": status,
                          "stock": float(row["관측재고"]), "lower": float(row["하한재고"]), "upper": float(row["상한재고"]),
                          "imbalance": float(row[count])})
    return items


def reset_station_panel():
    st.session_state.pop(SELECTED_STATION, None)
    st.session_state[MAP_RESET] = st.session_state.get(MAP_RESET, 0) + 1


def show_selected_station(analysis, row):
    station = row["대여소_ID"]
    header, back = st.columns([1.3, 1], vertical_alignment="center")
    header.subheader("선택 정류소 상세")
    back.container(horizontal=True, horizontal_alignment="right").button("← 목록으로 돌아가기", key="live_dashboard_back_to_priority", on_click=reset_station_panel)
    with st.container(border=True):
        st.markdown(f"**{station_label(station, {station: row['대여소명']})}**")
        st.caption(f"운영 상태 · {row['운영상태']}")
        stock, forecast, limits = st.columns(3)
        stock.metric("최신 관측 재고", format_count(row["관측재고"]))
        forecast.metric("예상 종료 재고", format_count(row["예상종료재고"]))
        bounds = f"{row['하한재고']:.0f}–{row['상한재고']:.0f}대" if pd.notna(row["하한재고"]) and pd.notna(row["상한재고"]) else "미확인"
        limits.metric("적정 재고", bounds)

        if analysis.reference_at is not None:
            reference = analysis.reference_at.hour
            if reference:
                st.markdown("**최근 3시간 이용량 비교**")
                pairs = recent_pairs(analysis, eligible_forecasts(analysis, baseline_for(analysis)), station=station)
                render_recent_usage_comparison(*paired_totals(pairs), integer_counts=True)
            projection = analysis.projection
            upcoming = projection.loc[projection["대여소_ID"].eq(station) & projection["기준_시간대"].between(reference, reference + 2)]
            if not upcoming.empty:
                st.markdown("**이후 3시간 재고 전망**")
                st.dataframe(upcoming[["기준_시간대", "대여예측건수", "반납예측건수", "예상종료재고", "부족량", "초과량"]], hide_index=True)
        if st.button("운영 상세 현황 보기", key="live_dashboard_open_detail"):
            st.session_state["live_station_preference"] = station
            st.switch_page("pages/live_details.py")


def show_station_panel(analysis, current):
    candidates = set(analysis.prediction["대여소_ID"]) | set(analysis.latest_stock["station_id"])
    stations = analysis.stations
    if candidates:
        stations = stations.loc[stations["대여소_ID"].isin(candidates)]
    status_columns = ["대여소_ID", "운영상태", "하한재고", "상한재고", "예상종료재고", "부족량", "초과량", "부족우선순위", "초과우선순위"]
    map_rows = stations.merge(current[status_columns], on="대여소_ID", how="left", validate="one_to_one")
    map_rows["관측재고"] = map_rows["대여소_ID"].map(analysis.latest_stock.set_index("station_id")["bike_count"])
    map_rows["운영상태"] = map_rows["운영상태"].fillna("범위 산출 불가").where(map_rows["관측재고"].notna(), "재고 미확인")
    visible = set(map_rows.dropna(subset=["위도", "경도"])["대여소_ID"])
    revision = st.session_state.get(MAP_RESET, 0)
    priority_key = f"live_dashboard_priority_{revision}"
    priority_state = st.session_state.get(priority_key, {})
    if not isinstance(priority_state, dict):
        priority_state = {}
    selected = st.session_state.get(SELECTED_STATION)
    hover = priority_state.get("hovered_station_id")
    picked = priority_state.get("selected_station_id")
    if selected not in visible:
        selected = None
    from_priority = selected is None and picked in visible
    if from_priority:
        selected = picked
        st.session_state[SELECTED_STATION] = picked
        st.session_state[SELECTION_REVISION] = st.session_state.get(SELECTION_REVISION, 0) + 1

    map_area, priority_area = st.columns([1.2, 1], gap="medium")
    with map_area:
        st.subheader("정류소 현황 지도", help="마커를 클릭하면 해당 정류소의 상세 정보를 확인할 수 있습니다.")
        if st.session_state.pop("live_map_reveal_station", False):
            st.session_state["live_map_status"] = "전체"
        status_filter = st.segmented_control("운영 상태 표시", ["전체", "공급부족", "적정", "공급과잉"],
                                             default="전체", key="live_map_status", label_visibility="collapsed")
        displayed = map_rows if status_filter in (None, "전체") else map_rows.loc[map_rows["운영상태"].eq(status_filter)]
        clicked = render_imbalance_map(displayed, key=f"live_dashboard_map_{revision}", selected_station_id=selected,
                                       hovered_station_id=hover if hover in visible else None, stock_column="관측재고",
                                       selection_revision=st.session_state.get(SELECTION_REVISION, 0))
        if clicked in set(displayed["대여소_ID"]) and (not from_priority or clicked == selected):
            selected = clicked
            st.session_state[SELECTED_STATION] = clicked
    with priority_area:
        if selected in visible:
            show_selected_station(analysis, map_rows.loc[map_rows["대여소_ID"].eq(selected)].iloc[0])
        else:
            st.subheader("우선 확인 정류소")
            items = priority_items(map_rows.loc[map_rows["대여소_ID"].isin(visible)])
            if items:
                result = render_priority_station_list(items, hovered_station_id=hover, key=priority_key, height=510)
                clicked = getattr(result, "selected_station_id", None)
                if clicked in visible:
                    st.session_state[SELECTED_STATION] = clicked
                    if clicked not in set(displayed["대여소_ID"]):
                        st.session_state["live_map_reveal_station"] = True
                    st.session_state[SELECTION_REVISION] = st.session_state.get(SELECTION_REVISION, 0) + 1
                    st.rerun()
            else:
                st.info("기준 시간대에 표시할 우선 확인 정류소가 없습니다.")


@st.fragment(run_every=REFRESH_SECONDS)
def render_dashboard():
    analysis = render_live_header("운영 대시보드", "live_dashboard")
    weather = observed_weather_for_chart(analysis)
    if analysis is None:
        st.subheader("정류소 현황 지도")
        try:
            stations = load_operating_stations()
        except (OSError, ValueError, KeyError):
            st.info("강서구 정류소 좌표를 읽지 못했습니다.")
        else:
            render_imbalance_map(stations, key="live_dashboard_station_locations", stock_column="관측재고")
        if not weather.empty:
            render_weather_charts(weather, pd.Timestamp(datetime.now(KST).date()))
        return
    current = with_station_names(analysis.reference_rows, analysis.stations)
    render_status_cards(analysis)
    show_station_panel(analysis, current)
    st.divider()
    usage, standard = daily_demand_chart_data(analysis, dashboard_rolling_forecast(analysis), baseline_for(analysis))
    left, right = st.columns(2, gap="large")
    with left:
        st.subheader(CHART_TITLE)
        for kind, key in (("대여", "rent"), ("반납", "return")):
            plot_chart(usage_figure(usage, standard, analysis.day, kind=kind), key=f"live_demand_{key}")
    with right:
        render_weather_charts(weather, analysis.day)


def render_weather_charts(weather, day):
    st.subheader("시간대별 기상 변화")
    temperature, humidity = observed_weather_figures(weather, day)
    plot_chart(temperature, key="live_weather")
    plot_chart(humidity, key="live_weather_humidity_wind")


render_dashboard()
