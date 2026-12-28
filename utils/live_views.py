"""Shared Streamlit controls and charts for live operations."""
from __future__ import annotations

from html import escape as html_escape
from datetime import datetime, timedelta
import re

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from psycopg import Error as DatabaseError
from psycopg.conninfo import make_conninfo
import streamlit as st
from utils.public_snapshot import public_mode

from utils.kakao_station_map import render_kakao_station_map
from utils.kma_weather import WeatherError, fetch_aws_hour, load_kma_api_key
from utils.live_analysis import LIVE_ANALYSIS_SCHEMA_VERSION, LiveAnalysisStore, LiveAnalysisView, OperationsDatabaseMismatch, STOCK_DELAY, load_live_analysis
from utils.live_data_probe import KST
from utils.live_display_history import read_day_records, rolling_chart_forecast
from utils.live_refresh import report_publications
from utils.live_operations import check_operations_database, load_neon_database_url
from utils.operations_assistant import render_operations_assistant
from utils.operations_detail_charts import USAGE_ACTUAL_COLORS, USAGE_ACTUAL_OPACITY, USAGE_PREDICTION_COLOR
from utils.page_header import render_page_title
from utils.promotion_map import get_kakao_map_js_key
from utils.weather_prediction_inputs import read_stored_forecasts, select_forecasts

STAGE_STATE = "live_policy_stage"


def plot_chart(figure, *, area=st, **kwargs):
    return area.plotly_chart(figure, config={"displayModeBar": False}, **kwargs)


def analysis_records(latest):
    if latest is None or latest.reference_at is None:
        return {}, None
    key = (latest.day.date(), latest.reference_at.hour)
    records = {} if public_mode() else report_publications(latest.publication, key[0])
    return {**records, key: None}, key


@st.cache_data(ttl=300, show_spinner=False)
def archived_analysis(publication):
    return load_live_analysis(publication.cutoff, publication=publication)


def analysis_for(records, key, latest):
    publication = records[key]
    if publication is None:
        return latest
    analysis = archived_analysis(publication)
    observed_key = (analysis.day.date(), analysis.reference_at.hour) if analysis.reference_at is not None else None
    if analysis.issue or observed_key != key:
        raise ValueError("선택한 분석 기준 시각을 확인할 수 없습니다.")
    return analysis


def select_operating_basis(date_area, hour_area, view, page_key, *, widget_keys=None):
    records, latest_key = analysis_records(view.analysis)
    if latest_key is None:
        return view
    days = sorted({day for day, _ in records}, reverse=True)
    saved_day, saved_hour = st.session_state.get("operating_basis", (None, None))
    day = saved_day if saved_day in days else latest_key[0]
    day_key, hour_key = widget_keys or (f"{page_key}_basis_day", f"{page_key}_basis_hour")
    if day_key in st.session_state and st.session_state[day_key] != day:
        st.session_state[day_key] = day
    day = date_area.selectbox(
        "운영 기준일", days, index=days.index(day), format_func=str,
        key=day_key, on_change=_save_basis_day, args=(day_key, latest_key),
    )
    hours = sorted([hour for date, hour in records if date == day], reverse=True)
    hour = saved_hour if saved_day == day and saved_hour in hours else hours[0]
    if hour_key in st.session_state and st.session_state[hour_key] != hour:
        st.session_state[hour_key] = hour
    hour = hour_area.selectbox(
        "분석 기준 시간대", hours, index=hours.index(hour),
        format_func=lambda value: f"{value:02d}:00",
        key=hour_key, on_change=_save_basis_hour, args=(day_key, hour_key, latest_key),
    )
    key = day, hour
    if key == latest_key:
        return view
    try:
        return LiveAnalysisView(analysis_for(records, key, view.analysis), view.last_attempt, None)
    except (ValueError, OSError, KeyError):
        return LiveAnalysisView(None, view.last_attempt, "선택한 분석 기록을 읽을 수 없습니다.")


def _save_basis_day(day_key, latest_key):
    day = st.session_state[day_key]
    st.session_state["operating_basis"] = (None if day == latest_key[0] else day, None)


def _save_basis_hour(day_key, hour_key, latest_key):
    key = st.session_state[day_key], st.session_state[hour_key]
    st.session_state["operating_basis"] = (None, None) if key == latest_key else key


def _request_live_refresh():
    st.session_state.pop("operating_basis", None)
    st.session_state["live_refresh_requested"] = True


@st.cache_resource(show_spinner=False)
def _cached_live_store(schema_version: int) -> LiveAnalysisStore:
    return LiveAnalysisStore()


def baseline_for(analysis):
    from utils import daily_forecast
    from utils.public_snapshot import table
    return table("baseline") if public_mode() else daily_forecast.baseline_for(analysis)


def eligible_forecasts(analysis, baseline):
    from utils import daily_forecast
    from utils.public_snapshot import table
    return table("eligible") if public_mode() else daily_forecast.eligible_forecasts(analysis, baseline)


def get_live_store():
    if public_mode():
        from utils.public_snapshot import SnapshotStore
        return SnapshotStore()
    return _cached_live_store(LIVE_ANALYSIS_SCHEMA_VERSION)


@st.cache_data(ttl=300, show_spinner=False)
def load_current_aws_weather(observed_at):
    """Read the current Gangseo observation when the Neon copy is unavailable."""
    try:
        return fetch_aws_hour(load_kma_api_key(), observed_at)
    except (WeatherError, OSError):
        return None


def format_time(value) -> str:
    return "미확인" if pd.isna(value) else value.astimezone(KST).strftime("%m-%d %H:%M:%S")


def format_count(value, unit="대") -> str:
    return "미확인" if pd.isna(value) else f"{value:,.0f}{unit}"


def scenario_basis(analysis):
    return analysis.day, analysis.reference_at, analysis.observed_at, analysis.prepared_at


def live_stage(analysis) -> int:
    if analysis is not None and st.session_state.get("live_policy_basis") == scenario_basis(analysis):
        return st.session_state.get(STAGE_STATE, 3)
    return 3


def station_display_name(station_id, name):
    if not isinstance(name, str) or not name.strip():
        return ""
    name = re.sub(r"^\s*\d+\s*\.\s*", "", name)
    name = re.sub(r"(\d+번)출구", r"\1 출구", name)
    pattern = rf"(?<![\w-]){re.escape(str(station_id))}(?![\w-])"
    name = re.sub(rf"\(\s*{pattern}\s*\)|{pattern}", "", name, flags=re.IGNORECASE)
    return " ".join(name.split()).strip(" ·-")


def station_label(station_id, labels):
    name = station_display_name(station_id, labels.get(station_id))
    return f"{station_id} {name}" if name else station_id


def plan_totals(response) -> dict:
    if response is None:
        return {}
    promo, relocation = response["promotion"], response["relocation"]
    return {
        "조치 전 부족량": response["baseline_shortage"], "프로모션 후 부족량": response["after_promotion"],
        "재배치 후 부족량": response["after_relocation"], "기대 프로모션 이동": float(promo["기대이동량"].sum()),
        "모의 프로모션 이동": int(promo["가상이동량"].sum()), "직접 재배치 이동": int(relocation["이동수량"].sum()),
    }


def usage_slot_counts(analysis, now: datetime) -> tuple[int, int, int] | None:
    """Return stored, overdue and due source slot counts when coverage was loaded."""
    slots = getattr(analysis, "source_slots", None)
    if slots is None:
        return None
    saved = set(slots["hour"])
    completed = (now - analysis.day.tz_localize(KST) - STOCK_DELAY) // timedelta(hours=1)
    due = set(range(max(0, min(24, completed))))
    return len(saved), len(due - saved), len(due)


def live_weather_context(analysis):
    """Summarize the weather already stored with the selected analysis in KST."""
    publication = getattr(analysis, "publication", None)
    cutoff = pd.Timestamp(publication.cutoff if publication else analysis.prepared_at).tz_convert(KST)
    day = analysis.day.date()
    metrics = {"기온": "기온(°C)", "강수량": "강수량(mm)", "습도": "습도(%)", "풍속": "풍속(m/s)"}

    def records(frame, *, time_col, extra_times=(), earliest=None):
        if frame.empty or time_col not in frame:
            return []
        data = frame.copy()
        for field in (time_col, *(name for name, _ in extra_times)):
            if field in data:
                data[field] = pd.to_datetime(data[field], utc=True, errors="coerce").dt.tz_convert(KST)
        times = data[time_col]
        selected = times.dt.date.eq(day)
        if earliest is None:
            selected &= times.le(cutoff)
        else:
            selected &= times.ge(earliest)
        for source, _ in extra_times:
            if source in ("received_at", "weather_received_at", "weather_issued_at", "as_of") and source in data:
                selected &= data[source].le(cutoff)
        sort_fields = [time_col, *(col for col in ("as_of", "received_at") if col in data)]
        data = data.loc[selected].sort_values(sort_fields).drop_duplicates(time_col, keep="last")
        result = []
        for row in data.to_dict("records"):
            values = {label: round(float(row[name]), 2) if pd.notna(row.get(name)) else None
                      for name, label in metrics.items()}
            if any(value is not None for value in values.values()):
                result.append({
                    "시각(KST)": row[time_col].strftime("%H:%M"),
                    **{label: row[key].strftime("%m-%d %H:%M") if pd.notna(row.get(key)) else None
                       for key, label in extra_times if key != "as_of"},
                    **values,
                })
        return result

    observed = records(analysis.observed_weather, time_col="observed_at",
                       extra_times=(("rain_start_at", "1시간 강수 구간 시작(KST)"), ("received_at", "수신 시각(KST)")))
    forecast = records(analysis.forecast_weather, time_col="target_at", earliest=analysis.reference_at or cutoff.floor("h"),
                       extra_times=(("weather_issued_at", "발표 시각(KST)"), ("weather_received_at", "수신 시각(KST)"),
                                    ("as_of", "")))
    return {"관측 지점": "강서 AWS(404)", "시간대별 실측": observed, "수요 예측에 저장된 기상 예보": forecast}


def live_ai_context(analysis, message=None, *, stage=None) -> dict:
    context = {"데이터 범위": "강서구 실시간 운영", "갱신 상태": message,
               "실제 운영 작업": "프로모션 발송 및 차량 작업 완료 기록 미확인"}
    if analysis is None:
        return context
    stage = live_stage(analysis) if stage is None else stage
    publication = getattr(analysis, "publication", None)

    def quantity(series):
        value = series.sum(min_count=1)
        return None if pd.isna(value) else float(value)

    reference = None if analysis.reference_at is None else f"{analysis.reference_at:%H}:00–{analysis.reference_at:%H}:59"
    forecasts = analysis.prediction
    if analysis.reference_at is not None:
        forecasts = forecasts.loc[forecasts["기준_시간대"].ge(analysis.reference_at.hour)]
    context.update({
        "운영 기준일": str(analysis.day.date()), "분석 기준 시간대": reference,
        "수집 실행 ID": publication.run_id if publication else None, "분석 갱신 시각(KST)": format_time(analysis.prepared_at),
        "실제 관측": {"재고 수집 시각(KST)": format_time(analysis.observed_at),
                    "확인 정류소 수": len(analysis.latest_stock), "확인 재고 합계(대)": quantity(analysis.latest_stock["bike_count"]),
                    "이용 실적 저장 시각(KST)": format_time(analysis.usage_at),
                    "당일 수집된 대여(건)": quantity(analysis.events["rent"]),
                    "당일 수집된 반납(건)": quantity(analysis.events["return"]),
                    "원본 조회 저장 시간대 수(24시간 중)": None if getattr(analysis, "source_slots", None) is None
                    else int(analysis.source_slots["hour"].nunique())},
        "수요 예측": {"입력 마감 시각(KST)": format_time(analysis.demand_cutoff),
                    "기준 시간대 이후 대여 예측(건)": quantity(forecasts["대여예측건수"]),
                    "기준 시간대 이후 반납 예측(건)": quantity(forecasts["반납예측건수"])},
        "기상": live_weather_context(analysis),
        "운영 시뮬레이션": {"기준 시간대 예상 운영 상태": analysis.reference_rows["운영상태"].value_counts().to_dict(),
                        "프로모션 단계": stage, "대응안 모의 효과": plan_totals(analysis.responses.get(stage)) or None},
        "분석 제약": analysis.issue, "데이터 안내": list(analysis.notes),
    })
    return context


KPI_ACCENT_COLORS = (
    "#447DB8",  # 1. 파랑
    "#269B83",  # 2. 초록
    "#E3A23B",  # 3. 노랑
    "#8B6BCB",  # 4. 보라
    "#E45756",  # 5. 코랄
    "#64748B",  # 6. 슬레이트
)

STATUS_KPI_COLORS = tuple(KPI_ACCENT_COLORS[index] for index in (4, 0, 2, 3))


def show_status_kpi_card(label, value, accent_color, help_text=None):
    """운영 현황 KPI를 색상 강조 카드로 표시한다."""
    tooltip = (
        f' title="{html_escape(str(help_text), quote=True)}"'
        if help_text else ""
    )
    st.markdown(
        f"""
        <div{tooltip} style="
            background: var(--secondary-background-color);
            color: var(--text-color);
            border: 1px solid rgba(128,128,128,0.25);
            border-top: 4px solid {accent_color};
            border-radius: 8px;
            padding: 12px 10px;
            min-height: 105px;
            box-sizing: border-box;
        ">
            <div style="
                font-size: 0.82rem;
                line-height: 1.35;
                opacity: 0.72;
                margin-bottom: 11px;
            ">
                {html_escape(str(label))}
            </div>
            <div style="
                font-size: 1.45rem;
                line-height: 1.25;
                font-weight: 700;
                color: {accent_color};
            ">
                {html_escape(str(value))}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_status_cards(analysis):
    rows = analysis.reference_rows.dropna(subset=["하한재고", "상한재고"])
    counts = rows["운영상태"].value_counts()
    cards = st.columns(4, gap="medium")
    statuses = (("공급부족", "공급 부족 정류소"), ("적정", "적정 정류소"), ("공급과잉", "공급 과잉 정류소"))
    for card, (status, label), color in zip(cards[:3], statuses, STATUS_KPI_COLORS[:3], strict=True):
        with card:
            value = f"{counts.get(status, 0):,}개" if not rows.empty else "미확인"
            show_status_kpi_card(label, value, color)
    with cards[3]:
        unmet = analysis.projection["예상_미충족대여수요"].sum(min_count=1)
        show_status_kpi_card("예상 미충족 대여 수요", format_count(unmet), STATUS_KPI_COLORS[3],
                             "재고 부족으로 충족하지 못할 것으로 예상되는 기준 시각 이후의 대여 수요입니다.")


def render_live_header(title: str, assistant_page: str, *, subtitle=None):
    now = datetime.now(KST)
    force = st.session_state.pop("live_refresh_requested", False)
    view = get_live_store().get(now, force=force and not public_mode())
    latest = view.analysis
    with st.container(key="live_dashboard_header"):
        st.markdown(
            """<style>
            .st-key-live_dashboard_header h1 { font-size: clamp(1.55rem, 3vw, 2.5rem) !important; }
            </style>""", unsafe_allow_html=True,
        )
        title_col, date_area, hour_area, refresh_col = st.columns(
            [3.7, 1.2, 1.15, 1.45], gap="small", vertical_alignment="center",
        )
        if latest is not None and latest.reference_at is not None:
            view = select_operating_basis(date_area, hour_area, view, assistant_page)
        else:
            date_area.metric("운영 기준일", "미확인" if latest is None else f"{latest.day:%Y-%m-%d}")
            hour_area.metric("분석 기준 시간대", "미확인")
        analysis = view.analysis
        with title_col:
            with st.container(horizontal=True, vertical_alignment="center"):
                render_page_title(title)
                if subtitle and analysis is not None:
                    st.caption(subtitle(analysis))
        st.session_state[f"{assistant_page}_historical"] = analysis is not None and analysis is not latest
        collected_at = format_time(None if analysis is None else analysis.observed_at)
        recorded_at = format_time(None if analysis is None else analysis.prepared_at)
        time_help = f"재고 수집 {collected_at} KST · 마지막 분석 {recorded_at} KST"
        with refresh_col.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center"):
            if public_mode():
                st.caption("저장 데이터", help=time_help)
            st.button(
                "최신 분석 갱신", key="refresh_live_analysis", disabled=public_mode(),
                on_click=_request_live_refresh,
                help=f"{time_help}\n\n최신 정상 발행본을 다시 읽습니다.",
            )

    if analysis is None:
        st.warning(view.message or "표시할 운영 분석이 없습니다.")
    else:
        if view.message:
            status = "마지막 정상 분석을 표시합니다." if analysis.issue is None else "확인된 데이터만 표시합니다."
            st.warning(f"갱신 지연 · {view.message} {status}")
        elif analysis is latest and not public_mode() and pd.notna(analysis.observed_at) and now - analysis.observed_at > STOCK_DELAY:
            st.warning(f"재고 갱신 지연 · 최근 재고 관측 이후 {int(STOCK_DELAY.total_seconds() / 60)}분을 넘었습니다.")
        for note in analysis.notes:
            if "실패" in note or "못했습니다" in note:
                st.warning(note)
    render_operations_assistant(assistant_page, context=live_ai_context(analysis, view.message))
    return analysis


def hourly_usage(events: pd.DataFrame, prediction: pd.DataFrame, day: pd.Timestamp) -> pd.DataFrame:
    actual = events.groupby("hour")[["rent", "return"]].sum(min_count=1)
    estimate = prediction.groupby("기준_시간대")[["대여예측건수", "반납예측건수"]].sum(min_count=1)
    table = pd.DataFrame(index=pd.RangeIndex(24, name="hour")).join(actual).join(estimate)
    table["시각"] = day + pd.to_timedelta(table.index, unit="h")
    return table


def dashboard_rolling_forecast(analysis):
    if public_mode():
        from utils.public_snapshot import manifest, table
        if manifest().get("has_rolling_prediction"):
            return table("rolling_prediction")
    return rolling_chart_forecast(analysis)


def daily_demand_chart_data(analysis, updated, baseline):
    """Keep confirmed actuals and the two forecast vintages independent."""
    events = analysis.events
    slots = getattr(analysis, "source_slots", None)
    hours = [] if slots is None else slots.loc[slots["status"].eq("success"), "hour"]
    events = events.loc[events["hour"].isin(hours)]
    if analysis.reference_at is not None:
        hour = analysis.reference_at.hour
        events = events.loc[events["hour"].lt(hour)]
        updated = updated.loc[updated["기준_시간대"].ge(hour)]
    if not analysis.prediction.empty:
        events = events.loc[events["station_id"].isin(analysis.prediction["대여소_ID"])]
    return hourly_usage(events, updated, analysis.day), hourly_usage(events.iloc[:0], baseline, analysis.day)


@st.cache_data(ttl=300, show_spinner=False)
def _cached_day_records(day, cutoff, publication, hour):
    return read_day_records(day, cutoff, publication, hour)


def operating_day_forecasts(analysis):
    publication = getattr(analysis, "publication", None)
    cutoff = publication.cutoff if publication else analysis.prepared_at
    local_cutoff = pd.Timestamp(cutoff).tz_convert(KST)
    hour = analysis.reference_at.hour if analysis.reference_at is not None else (
        24 if analysis.day.date() < local_cutoff.date() else local_cutoff.hour
    )
    if public_mode():
        from utils.public_snapshot import table
        return table("earlier"), analysis.prediction.loc[analysis.prediction["기준_시간대"].ge(hour)], table("weather"), table("states")
    earlier, weather, states = _cached_day_records(analysis.day, cutoff, publication, hour)
    return earlier, analysis.prediction.loc[analysis.prediction["기준_시간대"].ge(hour)], weather, states


@st.cache_data(ttl=300, show_spinner=False)
def _stored_chart_weather(targets, cutoff, database_target):
    try:
        url = make_conninfo(load_neon_database_url(), connect_timeout=5)
        if database_target and check_operations_database(url)["database_target"] != database_target:
            raise OperationsDatabaseMismatch("예보 저장 DB와 운영 DB가 다릅니다.")
        values = read_stored_forecasts(url, targets, cutoff, before_hour_end=True)
    except (OSError, RuntimeError, ValueError, DatabaseError):
        return pd.DataFrame()
    forecasts = select_forecasts(values, targets, cutoff)
    records = []
    for target, cycle in forecasts.items():
        selected = next((row for row in cycle if row.usable()), None)
        if selected:
            records.append({"target_at": target, "기온": selected.values[0], "강수량": selected.values[1],
                            "강수확률": selected.probability, "풍속": selected.values[2], "습도": selected.values[3]})
    return pd.DataFrame(records)


def operating_day_weather(analysis, archived):
    if public_mode():
        return archived
    candidates = archived
    publication = getattr(analysis, "publication", None)
    cutoff = publication.cutoff if publication else analysis.prepared_at
    if publication:
        from utils.daily_forecast import baseline_folder, forecast_path
        from utils.live_display_history import read_forecast_record
        path = forecast_path(baseline_folder(analysis.day, publication.database_target), analysis.day)
        if path.is_file():
            daily = read_forecast_record(path, analysis.day, cutoff)
            if not daily.empty:
                valid = daily["weather_received_at"].le(daily["as_of"]) & daily["weather_issued_at"].le(daily["weather_received_at"])
                candidates = pd.concat([daily.loc[valid], archived]).drop_duplicates("target_at", keep="last")
    available = set(candidates["target_at"]) if not candidates.empty else set()
    missing = [target.to_pydatetime() for target in pd.date_range(analysis.day.tz_localize(KST), periods=24, freq="h")
               if target not in available]
    stored = _stored_chart_weather(missing, cutoff, publication.database_target if publication else None) if missing else pd.DataFrame()
    return pd.concat([candidates, stored], ignore_index=True)


TOP_LEGEND = dict(orientation="h", x=1, xanchor="right", y=1.04, yanchor="bottom")


def format_day_chart(figure, day):
    figure.update_xaxes(type="date", tickformat="%H:%M", hoverformat="%H:%M", tick0=day, dtick=7200000,
                        range=[day - pd.Timedelta(minutes=30), day + pd.Timedelta(hours=23, minutes=30)])
    figure.update_layout(height=425, margin=dict(t=92, b=38, l=5, r=8), hovermode="x unified",
                         barmode="group", legend=TOP_LEGEND)
    return figure


def usage_figure(usage, baseline, day, *, kind=None):
    figure = go.Figure()
    for name, actual, forecast in (("대여", "rent", "대여예측건수"), ("반납", "return", "반납예측건수")):
        if kind is not None and name != kind:
            continue
        if usage[actual].notna().any():
            figure.add_bar(x=usage["시각"], y=usage[actual], name=f"실제 {name}",
                           marker=dict(color=USAGE_ACTUAL_COLORS[name], opacity=USAGE_ACTUAL_OPACITY))
        for source, label, dash in ((baseline, "일일 기준", "dot"), (usage, "갱신", "solid")):
            if source[forecast].notna().any():
                figure.add_scatter(x=source["시각"], y=source[forecast], name=f"{label} 예측 {name}",
                                   mode="lines+markers", connectgaps=False, line=dict(color=USAGE_PREDICTION_COLOR, dash=dash),
                                   hovertemplate="%{y:,.1f}건")
    figure.update_yaxes(title_text=f"{kind or '이용'} 건수", rangemode="tozero")
    return format_day_chart(figure, day).update_layout(height=300, margin=dict(t=52, b=28, l=5, r=8))


def weather_figure(observed_weather, forecast_weather, day):
    hours = pd.date_range(day, periods=24, freq="h")
    figure = make_subplots(specs=[[{"secondary_y": True}]])
    for weather, label, temperature_time, rain_time, color, rain_color in (
        (observed_weather, "실측", "observed_at", "rain_start_at", "#C25436", "#447DB8"),
        (forecast_weather, "예보", "target_at", "target_at", "#E3A23B", "#9EBEE5"),
    ):
        if weather.empty:
            continue
        temperature = _weather_plot_values(weather, temperature_time, "기온", hours)
        if temperature.notna().any():
            figure.add_scatter(x=hours, y=temperature, name=f"{label} 기온", mode="lines+markers", connectgaps=False,
                               line=dict(color=color), secondary_y=False, hovertemplate="%{y:.1f} °C")
        rain = _weather_plot_values(weather, rain_time, "강수량", hours)
        if rain.notna().any():
            figure.add_bar(x=hours, y=rain, name=f"{label} 강수량", marker_color=rain_color, secondary_y=True,
                           hovertemplate="%{x|%H:%M}부터 1시간 %{y:.1f} mm", opacity=.7)
    figure.update_yaxes(title_text="기온 (°C)", secondary_y=False)
    figure.update_yaxes(title_text="시간 강수량 (mm)", rangemode="tozero", showgrid=False, secondary_y=True)
    return format_day_chart(figure, day)


def observed_weather_figures(observed, day):
    temperature = weather_figure(observed, pd.DataFrame(), day)
    hours = pd.date_range(day, periods=24, freq="h")
    wind_humidity = make_subplots(specs=[[{"secondary_y": True}]])
    humidity = _weather_plot_values(observed, "observed_at", "습도", hours)
    if humidity.notna().any():
        wind_humidity.add_scatter(x=hours, y=humidity, name="실측 습도", mode="lines+markers",
                                  connectgaps=False, line=dict(color="#16756A"), hovertemplate="%{y:.1f}%",
                                  secondary_y=False)
    wind = _weather_plot_values(observed, "observed_at", "풍속", hours)
    if wind.notna().any():
        wind_humidity.add_bar(x=hours, y=wind, name="실측 풍속", marker_color="#7B6CBB", opacity=.68,
                              hovertemplate="%{y:.1f} m/s", secondary_y=True)
    wind_humidity.update_yaxes(title_text="습도 (%)", range=[0, 100], secondary_y=False)
    wind_humidity.update_yaxes(title_text="풍속 (m/s)", rangemode="tozero", showgrid=False, secondary_y=True)
    format_day_chart(wind_humidity, day)
    return tuple(figure.update_layout(height=300, margin=dict(t=52, b=28, l=5, r=8))
                 for figure in (temperature, wind_humidity))


def _weather_plot_values(weather, time_column, value_column, hours):
    if weather.empty or not {time_column, value_column} <= set(weather):
        return pd.Series(index=hours, dtype=float)
    timestamps = pd.to_datetime(weather[time_column], utc=True).dt.tz_convert("Asia/Seoul").dt.tz_localize(None)
    values = weather.set_index(timestamps)[value_column]
    return values.loc[~values.index.duplicated(keep="last")].reindex(hours)


def with_station_names(rows, stations):
    return rows.merge(stations[["대여소_ID", "대여소명", "위도", "경도"]], on="대여소_ID", how="left", validate="many_to_one")


def render_imbalance_map(rows, *, key, selected_station_id=None, hovered_station_id=None, stock_column="예상종료재고",
                         selection_revision=0):
    map_data = rows.dropna(subset=["위도", "경도"])
    if map_data.empty:
        st.info("지도에 표시할 전망과 정류소 좌표가 없습니다.")
        return None
    markers = [
        {"id": str(row["대여소_ID"]), "name": station_display_name(row["대여소_ID"], row["대여소명"]), "lat": float(row["위도"]), "lng": float(row["경도"]),
         "status": row.get("운영상태", "범위 산출 불가"),
         "stock_label": "관측 재고" if stock_column == "관측재고" else "예상 종료 재고",
         **{field: None if pd.isna(row.get(column)) else float(row[column]) for field, column in
            (("stock", stock_column), ("lower", "하한재고"), ("upper", "상한재고"),
             ("shortage", "부족량"), ("surplus", "초과량"))}}
        for row in map_data.to_dict("records")
    ]
    js_key = None if public_mode() else get_kakao_map_js_key()
    if not js_key:
        from utils.offline_map import station_map
        return station_map(markers, key, selected=selected_station_id or hovered_station_id)
    return render_kakao_station_map(marker_data=markers, js_key=js_key, key=key,
                                    selected_station_id=selected_station_id, hovered_station_id=hovered_station_id,
                                    selection_revision=selection_revision)
