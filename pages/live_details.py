"""Overview, station list and station drill-down for the shared live analysis."""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from utils.live_views import baseline_for, eligible_forecasts
from utils.daily_forecast import paired_totals, recent_pairs
from utils.daily_model_pipeline import DATA_DIR, STATION_PATH
from utils.live_analysis import REFRESH_SECONDS
from utils.live_display_history import day_bounds, day_stock, observed_station_status
from utils.live_inventory import DEMAND
from utils.live_views import (
    plot_chart, render_status_cards, format_count, hourly_usage, operating_day_forecasts, render_imbalance_map, render_live_header, station_label, with_station_names,
)
from utils.operations_detail_charts import render_recent_usage_comparison, live_stock_figure, usage_comparison_figure
from utils.operations_simulator import OUTPUT_DIR
from utils.suspect_usage import (
    get_suspect_candidates_signature, get_suspect_raw_source_signature, load_suspect_usage_from_raw_od,
    load_suspect_usage_hourly,
)

TABS = ("전체 운영 추이", "정류소별 운영 현황", "정류소별 상세 분석")
STATUS_COLORS = {"공급부족": "#E45756", "적정": "#447DB8", "공급과잉": "#E3A23B"}
STATUS_COMPARISON_COLORS = {
    "예측": ("#F39898", "#91BAE3", "#F7CE80"),
    "실제": ("#BE3838", "#30669B", "#C99B22"),
}
USAGE_COLUMNS = {"rent": "실제대여", "return": "실제반납", "대여예측건수": "예측대여", "반납예측건수": "예측반납"}
EVIDENCE_LABELS = {
    "기준_시간대": "시간", "관측시작재고": "시작 재고(대)", "예상종료재고": "예상 종료 재고(대)",
    "IFI": "IFI(대)", "IFI_등급": "IFI 등급", "목표만족률(%)": "목표 만족률(%)", "관측일수": "과거 관측일수(일)",
    "분포기반하한": "분포 기반 하한(대)", "분포기반상한": "분포 기반 상한(대)", "하한재고": "적정 하한(대)",
    "상한재고": "적정 상한(대)", "부족량": "예상 부족량(대)", "초과량": "예상 초과량(대)",
    "점검의심이용건수": "고장 의심(건)", "범위상태": "범위 산출 상태", "운영상태": "운영 상태",
}


def count_columns(table):
    return {key: st.column_config.NumberColumn(format="%d") for key in table.select_dtypes("number")}


def suspect_counts(day, hour):
    if hour is None:
        return None
    token = day.strftime("%Y%m%d")
    raw_signature = get_suspect_raw_source_signature(token, DATA_DIR, STATION_PATH)
    data, available, _ = load_suspect_usage_from_raw_od(token, raw_signature, DATA_DIR, STATION_PATH, aggregation_basis="출발시간")
    if not available:
        data, available, _ = load_suspect_usage_hourly(token, get_suspect_candidates_signature(OUTPUT_DIR))
    if not available:
        return None
    return data.loc[data["기준_시간대"].eq(hour)].set_index("대여소_ID")["점검의심이용건수"]


def status_figure(analysis, hour, observed, bounds, archived):
    actual = observed.assign(기준_시간대=observed["기준시각"].dt.hour).rename(columns={"정류소_ID": "대여소_ID"})
    actual = actual.sort_values("기준시각").drop_duplicates(["대여소_ID", "기준_시간대"], keep="last")
    fields = ["대여소_ID", "기준_시간대", "하한재고", "상한재고"]
    keys = fields[:2]
    expected = pd.concat([archived, analysis.projection], ignore_index=True).drop_duplicates(keys, keep="last")
    # For any hour with a saved projection, use its bounds for both bars.
    shared_bounds = pd.concat([bounds[fields], expected[fields]], ignore_index=True).drop_duplicates(keys, keep="last")
    actual = observed_station_status(actual, shared_bounds)
    fig = go.Figure()
    hours = pd.date_range(analysis.day, periods=24, freq="h")
    for label, data in (("예측", expected), ("실제", actual)):
        if data.empty:
            continue
        valid = data.dropna(subset=["하한재고", "상한재고"])
        counts = pd.crosstab(valid["기준_시간대"], valid["운영상태"])
        if counts.empty:
            continue
        for status, color in zip(STATUS_COLORS, STATUS_COMPARISON_COLORS[label], strict=True):
            values = counts.get(status, pd.Series(0, index=counts.index)).reindex(range(24))
            fig.add_bar(x=hours, y=values, name=f"{label} {status}", marker_color=color,
                        offsetgroup=label, hovertemplate="%{y:d}개소")
    half_hour = pd.Timedelta(minutes=30)
    fig.update_xaxes(type="date", range=[hours[0] - half_hour, hours[-1] + half_hour],
                     tickvals=hours, tickformat="%H:%M", hoverformat="%H:%M")
    fig.update_yaxes(tickformat="d")
    if hour is not None:
        fig.add_vrect(x0=hours[hour] - half_hour, x1=hours[hour] + half_hour,
                     fillcolor="#0F766E", opacity=.14, line_width=0)
    fig.update_layout(
        barmode="stack", height=560, margin=dict(t=12), xaxis_title="시간대", yaxis_title="정류소 수(개소)",
        hovermode="x unified", showlegend=False,
    )
    return fig


def render_status_heading():
    rows = []
    for label, colors in STATUS_COMPARISON_COLORS.items():
        items = "".join(
            f'<span style="white-space:nowrap"><span aria-hidden="true" style="color:{color}">■</span> {label} {state}</span>'
            for state, color in zip(STATUS_COLORS, colors, strict=True)
        )
        rows.append(f'<div style="display:flex;justify-content:flex-end;flex-wrap:wrap;gap:0 0.55rem">{items}</div>')
    st.markdown(
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:0.35rem 0.75rem;flex-wrap:wrap">'
        '<strong>시간대별 실제·예측 정류소 운영 상태 비교</strong>'
        f'<div aria-label="운영 상태 범례" style="margin-left:auto;font-size:0.78rem">{"".join(rows)}</div></div>',
        unsafe_allow_html=True,
    )


def render_overview(analysis, current, hour, suspects, prediction, observed, bounds, archived):
    st.subheader("현재 운영 현황")
    render_status_cards(analysis)
    st.subheader("시간대별 전체 운영 변화")
    usage = hourly_usage(analysis.events, prediction, analysis.day).rename(columns=USAGE_COLUMNS)
    left, right = st.columns(2)
    with left:
        if hour is not None:
            plot_chart(usage_comparison_figure(usage.rename_axis("기준_시간대").reset_index(), hour, live=True), key="live_overall_usage")
        else:
            st.info("운영 기준 시각과 이용량을 확인하면 비교 그래프를 표시합니다.")
    with right:
        render_status_heading()
        figure = status_figure(analysis, hour, observed, bounds, archived)
        if not figure.data:
            st.info("적정 재고 범위가 확인된 관측 또는 전망이 없습니다.")
        plot_chart(figure, key="live_overall_status")
    st.markdown("**시간대별 이용량 요약**")
    st.dataframe(usage[["시각", *USAGE_COLUMNS.values()]].assign(시각=usage["시각"].dt.strftime("%y-%m-%d %H:%M")),
                 hide_index=True, column_config=count_columns(usage))


def open_detail():
    st.session_state["live_detail_station"] = st.session_state["live_list_station"]
    st.session_state["live_operations_tabs"] = TABS[2]


def station_table_selection():
    selection = st.session_state.get("live_station_table", {}).get("selection", {})
    rows = selection.get("rows", [])
    visible = st.session_state.get("live_visible_station_rows", [])
    if rows and rows[0] < len(visible):
        st.session_state["live_list_station"] = visible[rows[0]]
        st.session_state["live_detail_station"] = visible[rows[0]]


def render_station_list(analysis, current, hour, suspects, pool, labels, latest):
    heading, filters, search, chooser, action = st.columns([2, 1, 1.25, 1.5, 1], vertical_alignment="bottom")
    heading.subheader("기준 시간대 정류소 목록")
    status = filters.selectbox("운영 상태", ["전체", *STATUS_COLORS, "범위 산출 불가", "재고 미확인"], key="live_detail_status")
    query = search.text_input("정류소명 또는 ID 검색", placeholder="예: ST-1253", key="live_station_search").strip()
    selected = chooser.selectbox("상세 분석할 정류소", pool, format_func=lambda key: station_label(key, labels), key="live_list_station")
    action.button("상세 분석", on_click=open_detail, type="primary", key="live_open_station")
    stations = analysis.stations.loc[analysis.stations["대여소_ID"].isin(pool)]
    rows = stations.merge(current.drop(columns=["대여소명", "위도", "경도"]), on="대여소_ID", how="left", validate="one_to_one")
    rows["정류소"] = rows["대여소_ID"].map(lambda key: station_label(key, labels))
    rows["관측재고"] = rows["대여소_ID"].map(latest)
    rows["운영상태"] = rows["운영상태"].fillna("범위 산출 불가").where(rows["관측재고"].notna(), "재고 미확인")
    if status != "전체":
        rows = rows.loc[rows["운영상태"].eq(status)]
    if query:
        rows = rows.loc[rows["정류소"].str.contains(query, case=False, regex=False, na=False)]
    if rows.empty:
        st.caption("조건에 해당하는 정류소가 없습니다.")
        return
    rows = rows.sort_values(["부족량", "초과량", "대여소_ID"], ascending=[False, False, True])
    events = analysis.events.loc[analysis.events["hour"].eq(hour)].set_index("station_id")
    forecast = analysis.prediction.loc[analysis.prediction["기준_시간대"].eq(hour)].set_index("대여소_ID")
    rows = rows.join(events[["rent", "return"]], on="대여소_ID").join(forecast[DEMAND].add_prefix("원_"), on="대여소_ID")
    rows["고장 의심"] = pd.NA if suspects is None else rows["대여소_ID"].map(suspects).fillna(0)
    map_area, table_area = st.columns(2, gap="medium")
    visible = rows["대여소_ID"].tolist()
    with map_area:
        if st.session_state.get("live_operations_tabs", TABS[0]) == TABS[1]:
            map_input = selected if selected in visible else None
            old_input = st.session_state.get("live_list_last_map_input")
            st.session_state["live_list_last_map_input"] = map_input
            marker = render_imbalance_map(rows, key="live_list_map", selected_station_id=map_input)
            if marker in visible and marker != map_input and old_input == map_input:
                st.session_state["live_list_map_request"] = marker
                st.rerun()
    display = rows.rename(columns={"운영상태": "운영 상태", "관측재고": "관측 재고", "예상종료재고": "예상 종료 재고",
                                   "rent": "실제 대여", "return": "실제 반납", "원_대여예측건수": "예측 대여", "원_반납예측건수": "예측 반납"})
    columns = ["정류소", "운영 상태", "관측 재고", "예상 종료 재고", "하한재고", "상한재고", "부족량", "부족우선순위",
               "초과량", "초과우선순위", "실제 대여", "예측 대여", "실제 반납", "예측 반납", "예상_미충족대여수요", "고장 의심"]
    st.session_state["live_visible_station_rows"] = visible
    table_area.dataframe(display[columns], hide_index=True, height=510, column_config=count_columns(display[columns]),
                         key="live_station_table", selection_mode="single-row", on_select=station_table_selection)


def render_station_detail(analysis, current, hour, suspects, pool, labels, latest, prediction, observed, bounds, eligible, archived):
    heading, chooser = st.columns([4.4, 1.6], vertical_alignment="center")
    heading.subheader("정류소별 상세 분석")
    station = chooser.selectbox("분석 정류소", pool, format_func=lambda key: station_label(key, labels), key="live_detail_station")
    reference = current.loc[current["대여소_ID"].eq(station)]
    row = {} if reference.empty else reference.iloc[0]
    status = row.get("운영상태", "미확인")
    cards = st.columns(6, gap="small")
    cards[0].metric("기준 시간대 상태", status)
    cards[1].metric("관측 재고", format_count(latest.get(station)))
    cards[2].metric("적정 하한", format_count(row.get("하한재고")))
    cards[3].metric("적정 상한", format_count(row.get("상한재고")))
    if status == "공급부족":
        cards[4].metric("예상 부족량", format_count(row["부족량"]))
    elif status == "공급과잉":
        cards[4].metric("예상 초과량", format_count(row["초과량"]))
    else:
        cards[4].metric("예상 부족·초과량", format_count(0 if status == "적정" else None))
    cards[5].metric("고장 의심", format_count(None if suspects is None else suspects.get(station, 0), "건"))
    if station not in latest.index:
        st.info("최신 재고 미확인 · 이 정류소는 운영 판단 및 대응안에서 제외됩니다.")

    events = analysis.events.loc[analysis.events["station_id"].eq(station)]
    usage = hourly_usage(events, prediction.loc[prediction["대여소_ID"].eq(station)], analysis.day)
    st.markdown("##### 시간대별 재고 변화")
    rows = analysis.projection.loc[analysis.projection["대여소_ID"].eq(station)]
    station_bounds = bounds.loc[bounds["대여소_ID"].eq(station)].set_index("기준_시간대").reindex(range(24))
    past = archived.loc[archived["대여소_ID"].eq(station)] if not archived.empty else rows.iloc[:0]
    evidence = pd.concat([past, rows]).set_index("기준_시간대").combine_first(station_bounds).reindex(range(24))
    observed = observed.loc[observed["정류소_ID"].eq(station)].sort_values("기준시각")
    figure = live_stock_figure(analysis.day, hour, observed, pd.concat([past, rows], ignore_index=True), evidence)
    plot_chart(figure, key="live_station_stock")
    recent_title, window = st.columns([4.4, 1.6], vertical_alignment="center")
    recent_title.markdown("##### 최근 이용량 비교")
    recent_hours = window.selectbox("최근 이용량 비교 시간", [2, 3], index=1,
                                    format_func=lambda hours: f"최근 {hours}시간", key="live_recent_window")
    pairs = recent_pairs(analysis, eligible, hours=recent_hours, station=station)
    render_recent_usage_comparison(*paired_totals(pairs), integer_counts=True)
    st.markdown("##### 시간대별 실제 이용량과 모델 예측량 비교")
    if hour is not None:
        chart_data = usage.rename(columns=USAGE_COLUMNS).rename_axis("기준_시간대").reset_index()
        plot_chart(usage_comparison_figure(chart_data, hour, live=True), key="live_station_usage")
    with st.expander("재고 범위 산출 근거 확인"):
        evidence["점검의심이용건수"] = pd.NA
        if hour is not None and suspects is not None:
            evidence.loc[hour, "점검의심이용건수"] = suspects.get(station, 0)
        evidence["범위상태"] = evidence["범위상태"].fillna("확인 불가")
        evidence.index = [f"{value:02d}:00" for value in evidence.index]
        display = evidence.rename_axis("기준_시간대").reset_index().reindex(columns=list(EVIDENCE_LABELS)).rename(columns=EVIDENCE_LABELS)
        st.dataframe(display, hide_index=True, column_config=count_columns(display))


@st.fragment(run_every=REFRESH_SECONDS)
def render_details():
    analysis = render_live_header("운영 상세 현황", "live_details")
    if analysis is None:
        return
    current = with_station_names(analysis.reference_rows, analysis.stations)
    latest = analysis.latest_stock.set_index("station_id")["bike_count"]
    station_ids = set(analysis.prediction["대여소_ID"]) | set(latest.index) | set(analysis.events["station_id"])
    if not station_ids:
        st.info("상세 현황을 표시할 정류소 데이터가 없습니다.")
        return
    labels = analysis.stations.set_index("대여소_ID")["대여소명"].to_dict()
    pool = sorted(station_ids, key=lambda station: (station not in latest.index, station))
    dashboard_selection = st.session_state.pop("live_station_preference", None)
    list_selection = st.session_state.pop("live_list_map_request", None)
    if dashboard_selection in station_ids:
        st.session_state["live_operations_tabs"] = TABS[2]
    selection = dashboard_selection if dashboard_selection in station_ids else list_selection
    if selection in station_ids:
        st.session_state["live_detail_station"] = selection
        st.session_state["live_list_station"] = selection
    hour = None if analysis.reference_at is None else analysis.reference_at.hour
    suspects = suspect_counts(analysis.day, hour)
    _, future, _, archived = operating_day_forecasts(analysis)
    baseline = baseline_for(analysis)
    eligible = eligible_forecasts(analysis, baseline)
    earlier = eligible if hour is None else eligible.loc[eligible["기준_시간대"].lt(hour)]
    prediction = pd.concat([earlier, future], ignore_index=True).drop_duplicates(["대여소_ID", "기준_시간대"], keep="last")
    observed, bounds = day_stock(analysis), day_bounds(analysis)
    overview, stations, detail = st.tabs(TABS, key="live_operations_tabs", on_change="rerun")
    with overview:
        render_overview(analysis, current, hour, suspects, prediction, observed, bounds, archived)
    with stations:
        render_station_list(analysis, current, hour, suspects, pool, labels, latest)
    with detail:
        render_station_detail(analysis, current, hour, suspects, pool, labels, latest, prediction, observed, bounds, eligible, archived)


render_details()
