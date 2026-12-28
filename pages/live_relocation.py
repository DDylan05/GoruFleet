"""Vehicle assignment and Kakao routes for the shared live relocation plan."""
import pandas as pd
import streamlit as st
from utils.public_snapshot import public_mode
import streamlit.components.v1 as components

from utils.live_analysis import REFRESH_SECONDS
from utils.live_views import show_status_kpi_card, station_label, format_count, live_stage, plan_totals, render_live_header, scenario_basis
from utils.promotion_map import get_kakao_map_js_key
from utils.relocation_planner import assign_vehicles, build_default_vehicle_selections, build_vehicle_visit_plan, match_supply_demand
from utils.relocation_route_ui import (
    attach_station_coordinates, build_station_selection_table, build_vehicle_routes, create_kakao_map_html, create_work_order_excel,
)


ROUTE_MAP_HEIGHT = 570


def route_bounds(visits, routes):
    coordinates = pd.concat([visits[["위도", "경도"]], *(route["route_points"][["위도", "경도"]] for route in routes.values())]).dropna()
    low, high = coordinates.min(), coordinates.max()
    return [float(low["위도"]), float(low["경도"]), float(high["위도"]), float(high["경도"])]


def render_vehicle_selection(analysis, response, vehicle, basis, *, historical=False):
    source = response.get("relocation_input")
    if source is None:
        st.info("현재 분석의 정류소별 재배치 입력이 없습니다.")
        return
    if historical:
        draft = build_default_vehicle_selections(response["relocation"])
    elif st.session_state.get("live_draft_basis") != basis:
        st.session_state["live_draft_basis"] = basis
        st.session_state["live_assignment_draft"] = build_default_vehicle_selections(response["relocation"])
    if not historical:
        draft = st.session_state["live_assignment_draft"]
    table = build_station_selection_table(response["relocation_supply"], response["relocation_demand"], draft, vehicle)
    if table.empty:
        st.info("담당 차량을 지정할 공급·수요 정류소가 없습니다.")
        return
    labels = analysis.stations.set_index("대여소_ID")["대여소명"].to_dict()
    table["정류소명"] = [station_label(key.split("::", 1)[1], labels) for key in table.index]
    st.markdown(f"**차량 {vehicle} 담당 정류소**")
    revision = st.session_state.get("live_assignment_revision", 0)
    edited = st.data_editor(
        table, hide_index=True, height=390, disabled=True if historical else ["구분", "정류소명", "수량"],
        key=f"live_vehicle_editor_{hash(basis)}_{revision}_{vehicle}",
        column_config={"선정": st.column_config.CheckboxColumn("선정", help="선정하면 해당 차량으로 배정됩니다."),
                       "수량": st.column_config.NumberColumn("가능/필요량(대)", format="%d")},
    )
    chosen = edited.loc[edited["선정"].fillna(False)]
    other = 3 - vehicle
    assignments = {}
    for kind, label in (("supply", "공급"), ("demand", "수요")):
        key = f"{kind}_ids"
        selected = chosen.loc[chosen["구분"].eq(label)].index.str.split("::", n=1).str[1].tolist()
        draft[vehicle][key] = selected
        draft[other][key] = [station for station in draft[other][key] if station not in selected]
        assignments[kind] = {station: owner for owner, selection in draft.items() for station in selection[key]}
    st.caption(f"공급 {len(draft[vehicle]['supply_ids'])}곳 · 수요 {len(draft[vehicle]['demand_ids'])}곳")
    apply, reset = st.columns(2)
    recalculate = apply.button("작업 배치 반영 및 경로 갱신", type="primary", key="live_apply_assignments", disabled=historical)
    restore = reset.button("자동 배정 복원", key="live_restore_assignments", disabled=historical)
    if recalculate or restore:
        st.session_state["live_assignment_revision"] = revision + 1
        st.session_state["live_route_update"] = basis
        if restore:
            st.session_state.pop("live_manual_relocation", None)
            st.session_state.pop("live_draft_basis", None)
        else:
            plan, _, demand = match_supply_demand(
                source, analysis.stations, selected_supply_ids=assignments["supply"],
                selected_demand_ids=assignments["demand"], vehicle_assignments=assignments,
            )
            st.session_state["live_manual_relocation"] = (basis, assign_vehicles(plan), demand)
        st.rerun()


@st.fragment(run_every=REFRESH_SECONDS)
def render_relocation():
    analysis = render_live_header("직접 재배치 계획", "live_relocation",
                                  subtitle=lambda selected: f"적용 시나리오: {live_stage(selected)}단계")
    if analysis is None:
        return
    stage = live_stage(analysis)
    historical = st.session_state["live_relocation_historical"]
    response = analysis.responses.get(stage)
    if response is None:
        st.info("공통 기준 시간대에 직접 재배치를 계산할 수 있는 데이터가 없습니다.")
        return
    plan = response["relocation"]
    totals = plan_totals(response)
    basis = (scenario_basis(analysis), stage, tuple(totals.values()))
    manual = st.session_state.get("live_manual_relocation")
    if not historical and manual is not None and manual[0] == basis:
        plan, demand = manual[-2:]
        totals["직접 재배치 이동"] = int(plan["이동수량"].sum())
        totals["재배치 후 부족량"] = int(demand["잔여부족량"].sum())
    st.subheader("재배치 현황")
    for card, (label, value, color) in zip(st.columns(4), (
        ("공급 가능량", response["relocation_supply"]["공급가능량"].sum(), "#447DB8"),
        ("공급 필요량", response["relocation_demand"]["필요수량"].sum(), "#269B83"),
        ("총 이동 예정량", totals["직접 재배치 이동"], "#E3A23B"),
        ("매칭 후 잔여 부족량", totals["재배치 후 부족량"], "#8B6BCB"),
    ), strict=True):
        with card:
            show_status_kpi_card(label, format_count(value), color)
    st.subheader("차량별 경로 및 작업 배치")
    with st.container(horizontal=True, vertical_alignment="bottom"):
        vehicle = st.radio("차량 선택", [1, 2], format_func=lambda value: f"차량 {value}",
                           horizontal=True, key="live_vehicle_selector")
        request = st.button("카카오 도로 경로 조회", key="live_route_request",
                            disabled=public_mode() or historical or plan.empty)
    jobs = plan.loc[plan["차량번호"].eq(vehicle)]
    left, right = st.columns([1, 1.05], gap="large")
    if not plan.empty:
        visits = attach_station_coordinates(build_vehicle_visit_plan(plan), stations=analysis.stations)
        stops = visits.loc[visits["차량번호"].eq(vehicle)]
    with right:
        st.markdown("### 작업 배치 조정")
        work, selection = st.tabs(["작업 배치", "정류소 선정"])
        with work:
            st.markdown("**수거 및 배치 작업**")
            if jobs.empty:
                st.info("해당 차량에 배정된 작업이 없습니다.")
            else:
                jobs_display = {"차량작업순번": "작업 순번", "공급정류소명": "수거 정류소", "수요정류소명": "배치 정류소",
                                "이동수량": "이동 대수", "직선거리_m": "직선거리(m)"}
                st.dataframe(jobs[list(jobs_display)].rename(columns=jobs_display), hide_index=True, height=250)
                st.markdown("**방문 순서 및 작업 정보**")
                visits_display = {"방문순서": "방문 순서", "방문유형": "작업 유형", "정류소명": "정류소", "작업수량": "작업 대수"}
                st.dataframe(stops[list(visits_display)].rename(columns=visits_display), hide_index=True, height=240)
        with selection:
            render_vehicle_selection(analysis, response, vehicle, basis, historical=historical)
    refresh = st.session_state.pop("live_route_update", None) == basis
    if plan.empty:
        return
    route_columns = ["차량번호", "공급정류소_ID", "수요정류소_ID", "이동수량"]
    key = (*basis, tuple(plan[route_columns].itertuples(index=False, name=None)))
    with left:
        if not (public_mode() or historical) and (request or refresh):
            st.session_state["live_vehicle_routes"] = (key, *build_vehicle_routes(visits))
        stored = st.session_state.get("live_vehicle_routes")
        routes, errors = stored[1:] if stored is not None and stored[0] == key else ({}, {})
        common_bounds = route_bounds(visits, routes)
        js_key = None if public_mode() else get_kakao_map_js_key()
        st.markdown(f"### 차량 {vehicle} 방문 경로")
        if stops.empty:
            st.info("배정된 작업이 없습니다.")
        else:
            summary = f"작업 묶음 {len(jobs):,}건 · 이동 예정량 {jobs['이동수량'].sum():,}대 · 방문 {len(stops):,}곳"
            route = routes.get(vehicle)
            if route is None:
                if vehicle in errors:
                    st.warning(errors[vehicle])
                route = {"route_points": stops[["위도", "경도"]], "distance_m": None, "marker_only": True}
            if route["distance_m"] is not None:
                summary += f" · 도로 경로 {route['distance_m'] / 1000:,.1f}km"
            elif js_key:
                summary += " · 도로 거리 미확인"
            else:
                summary += " · 도로 거리 미확인 (지도는 직선 연결)"
            st.caption(summary)
            if js_key:
                html = create_kakao_map_html(route, stops, js_key, common_bounds=common_bounds, height=ROUTE_MAP_HEIGHT)
                components.html(html, height=ROUTE_MAP_HEIGHT, scrolling=False)
            else:
                from utils.offline_map import coordinate_map
                points = stops.rename(columns={"정류소_ID": "id", "정류소명": "name"})
                coordinate_map(points, f"visits_{vehicle}", paths=[route["route_points"]], status="방문유형",
                               height=ROUTE_MAP_HEIGHT, bounds=common_bounds, hover_fields=("방문순서", "작업수량"),
                               hover_template="%{customdata[2]}번 · %{customdata[0]} %{customdata[1]}<br>"
                                              "작업 %{customdata[3]}대<extra>%{fullData.name}</extra>")
    st.divider()
    st.subheader("배차 계획 확정 및 전달")
    download, send = st.columns(2)
    download.download_button("차량별 작업지시서 Excel 다운로드", data=create_work_order_excel(plan, visits),
                             file_name=f"relocation_{analysis.day:%Y%m%d}_{analysis.reference_at:%H}.xlsx",
                             mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    send.container(horizontal=True, horizontal_alignment="right").button("기사에게 일정 전달", disabled=True, help="기사에게 일정을 전송하는 연동이 준비되지 않았습니다.")


render_relocation()
