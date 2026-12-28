"""Promotion scenarios built from the shared live operating analysis."""
import pandas as pd
import streamlit as st
from utils.public_snapshot import public_mode
import streamlit.components.v1 as components

from utils.live_analysis import LIVE_STAGES, REFRESH_SECONDS
from utils.live_views import STAGE_STATE, live_stage, plan_totals, plot_chart, render_live_header, scenario_basis
from utils.promotion_charts import (
    MILEAGE_COLOR, build_promotion_settings_display, movement_figures, scenario_metrics, show_promotion_kpi_card, stage_figures,
)
from utils.promotion_map import create_promotion_kakao_map_html, get_kakao_map_js_key
from utils.promotion_simulator import DEFAULT_PROMOTION_SETTINGS, load_current_promotion_settings


@st.dialog("프로모션 시나리오 확인")
def confirm_scenario(key, stage, totals):
    st.write(f"프로모션 {stage}단계 · 모의 이동 {totals['모의 프로모션 이동']:,}대")
    if st.session_state.get("live_review_prompt") != key:
        if st.button("선택한 시나리오 적용", type="primary", key="apply_promotion"):
            st.session_state[STAGE_STATE] = stage
            st.session_state["live_policy_basis"] = key[0]
            st.session_state["live_review_prompt"] = key
            st.rerun()
        return
    st.write("적용된 시나리오로 직접 재배치를 검토하시겠습니까?")
    st.caption('프로모션을 적용한 재배치를 설정하시려면 "예"를 눌러 설정하셔야 합니다.')
    yes, no = st.columns(2)
    if yes.button("예", type="primary", key="review_relocation"):
        st.session_state.pop("live_review_prompt", None)
        st.switch_page("pages/live_relocation.py")
    if no.button("아니오", key="stay_promotion"):
        st.session_state.pop("live_review_prompt", None)
        st.rerun()


@st.fragment(run_every=REFRESH_SECONDS)
def render_promotion():
    analysis = render_live_header("프로모션 시뮬레이션", "live_promotion")
    if analysis is None:
        return
    basis = scenario_basis(analysis)
    current_stage = live_stage(analysis)
    if st.session_state.get("live_promotion_preview_basis") != basis:
        st.session_state["live_promotion_preview_basis"] = basis
        if "live_promotion_stage_widget" in st.session_state:
            st.session_state["live_promotion_stage_widget"] = current_stage
    stage = st.radio("프로모션 단계", LIVE_STAGES, index=LIVE_STAGES.index(current_stage),
                     format_func=lambda value: f"{value}단계", horizontal=True,
                     key="live_promotion_stage_widget")
    response = analysis.responses.get(stage)
    if response is None:
        st.info("공통 기준 시간대에 시뮬레이션을 계산할 수 있는 데이터가 없습니다.")
        return
    plan = response["promotion"]
    totals = plan_totals(response)
    settings = response.get("promotion_settings") or load_current_promotion_settings()
    comparison = pd.DataFrame.from_dict({value: scenario_metrics(scenario)
                                         for value, scenario in sorted(analysis.responses.items())}, orient="index")
    with st.expander("프로모션 시뮬레이션 설정 확인"):
        st.dataframe(build_promotion_settings_display(DEFAULT_PROMOTION_SETTINGS, settings), hide_index=True)
    st.subheader("선택 시나리오 주요 지표")
    for card, (label, fmt, color) in zip(st.columns(4), (
        ("기대 이동량", ",.1f", "#447DB8"), ("예상 마일리지 비용", ",.0f", MILEAGE_COLOR),
        ("모의 부족량 감소율", ".2f", "#E3A23B"), ("모의 초과량 감소율", ".2f", "#8B6BCB"),
    ), strict=True):
        value = comparison.at[stage, label]
        unit = {"기대 이동량": "대", "예상 마일리지 비용": "원"}.get(label, "%")
        with card:
            show_promotion_kpi_card(label, f"{value:{fmt}}{unit}" if pd.notna(value) else "자료 없음", color)
    st.subheader("단계별 시나리오 비교")
    base, effect = st.columns(2, gap="large")
    movement, reductions = stage_figures(comparison)
    base.markdown("**단계별 기대 이동량 및 예상 마일리지 비용**")
    plot_chart(movement, area=base, key="live_promotion_stages")
    effect.markdown("**단계별 모의 부족량·초과량 감소율**")
    plot_chart(reductions, area=effect, key="live_promotion_effect")
    distance, links = st.columns(2, gap="large")
    distribution, connections = movement_figures({value: analysis.responses[value]["promotion"] for value in comparison.index}, settings)
    distance.markdown("**거리 구간별 기대 이동량 분포**")
    plot_chart(distribution, area=distance, key="live_promotion_distances")
    links.markdown("**연결 1건당 기대 이동량**")
    plot_chart(connections, area=links, key="live_promotion_connections")
    st.subheader(f"{analysis.reference_at:%H}시 정류소 간 이동 계획")
    if plan.empty:
        st.info("현재 정책 조건을 충족하는 프로모션 이동이 없습니다.")
    else:
        left, right = st.columns([1, 1.35], gap="large")
        with left:
            st.markdown("**공급·수요 정류소 이동 관계 지도**")
            js_key = None if public_mode() else get_kakao_map_js_key()
            if js_key:
                try:
                    components.html(create_promotion_kakao_map_html(plan, js_key), height=510, scrolling=False)
                except (OSError, ValueError, KeyError):
                    st.warning("이동 계획을 카카오 지도에 표시할 수 없습니다.")
            else:
                from utils.offline_map import promotion_map
                promotion_map(plan, analysis.stations)
        with right:
            st.markdown("**시간대별 이동 계획 요약**")
            columns = {"기준시각": "기준 시각", "공급정류소": "공급 정류소", "수요정류소": "수요 정류소",
                       "직선거리_km": "직선거리(km)", "계획이동량": "계획 이동량(대)", "기대이동량": "기대 이동량(대)",
                       "가상이동량": "가상 이동량(대)", "기대마일리지_원": "예상 마일리지 비용(원)"}
            display = plan.assign(기준시각=pd.to_datetime(plan["기준시각"]).dt.strftime("%Y-%m-%d %H:%M"))
            st.dataframe(display.sort_values("기대이동량", ascending=False)[list(columns)].rename(columns=columns),
                         hide_index=True, height=460, column_config={"직선거리(km)": st.column_config.NumberColumn(format="%.2f"),
                                                                     "기대 이동량(대)": st.column_config.NumberColumn(format="%.1f")})
        with st.expander("전체 이동 계획 계산 상세 내역"):
            st.dataframe(display, hide_index=True, height=400)
            st.download_button("전체 이동 계획 CSV 다운로드", plan.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"promotion_transfer_{analysis.day:%Y%m%d}_{analysis.reference_at:%H}_stage{stage}.csv")
    key = (basis, stage, tuple(totals.values()))
    with st.container(horizontal=True, vertical_alignment="center"):
        st.subheader("프로모션 실행")
        st.caption(f"검토에 적용한 시나리오: {current_stage}단계")
    historical = st.session_state["live_promotion_historical"]
    confirm = st.button("선택한 시나리오 확인", type="primary", key="confirm_promotion", disabled=historical)
    if not historical and (confirm or st.session_state.get("live_review_prompt") == key):
        confirm_scenario(key, stage, totals)


render_promotion()
