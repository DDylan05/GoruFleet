"""Shared relocation sheet, visit coordinates and Kakao route presentation."""

import json
from html import escape
from io import BytesIO

import pandas as pd
import streamlit as st

from utils.relocation_planner import load_station_master
from utils.project_secrets import load_secret
from utils.route_api import get_vehicle_route


def build_station_selection_table(
    supply_df,
    demand_df,
    vehicle_selections,
    vehicle_number,
):
    """선택한 차량의 공급·수요 후보 목록을 표시용 표로 만든다."""
    selection = vehicle_selections.get(vehicle_number, {})
    selected_supply_ids = set(map(str, selection.get("supply_ids", [])))
    selected_demand_ids = set(map(str, selection.get("demand_ids", [])))

    supply_view = pd.DataFrame({
        "구분": "공급",
        "정류소명": supply_df["정류소명"].astype(str),
        "수량": supply_df["공급가능량"].astype(int),
        "선정": supply_df["공급정류소_ID"].astype(str).isin(selected_supply_ids),
    })
    supply_view.index = "공급::" + supply_df["공급정류소_ID"].astype(str)

    demand_view = pd.DataFrame({
        "구분": "수요",
        "정류소명": demand_df["정류소명"].astype(str),
        "수량": demand_df["필요수량"].astype(int),
        "선정": demand_df["수요정류소_ID"].astype(str).isin(selected_demand_ids),
    })
    demand_view.index = "수요::" + demand_df["수요정류소_ID"].astype(str)

    result = pd.concat([supply_view, demand_view])
    result.index.name = "station_key"
    return result


def create_work_order_excel(assigned_plan_df, visit_df):
    """차량별 작업지시서와 전체 매칭 결과를 Excel로 저장한다."""

    visit_df = visit_df.copy()
    if "작업설명" not in visit_df.columns:
        visit_df["작업설명"] = ""
    else:
        visit_df["작업설명"] = visit_df["작업설명"].fillna("")
    if "고장 의심 이용 건수(건)" not in visit_df.columns:
        visit_df["고장 의심 이용 건수(건)"] = 0
    else:
        visit_df["고장 의심 이용 건수(건)"] = pd.to_numeric(
            visit_df["고장 의심 이용 건수(건)"], errors="coerce"
        ).fillna(0).astype(int)

    output = BytesIO()

    visit_columns = [
        "방문순서",
        "방문유형",
        "정류소_ID",
        "정류소명",
        "작업수량",
        "상대정류소명",
        "묶음거리_m",
        "작업설명",
        "고장 의심 이용 건수(건)",
    ]

    with pd.ExcelWriter(output, engine="openpyxl") as writer:

        for vehicle_number in [1, 2]:

            vehicle_data = visit_df[
                visit_df["차량번호"] == vehicle_number
            ].copy()

            vehicle_data = vehicle_data.sort_values("방문순서")
            if "방문유형" in vehicle_data.columns and "작업수량" in vehicle_data.columns:
                vehicle_data.loc[
                    vehicle_data["방문유형"].eq("점검 방문"), "작업수량"
                ] = None

            available_columns = [
                col for col in visit_columns
                if col in vehicle_data.columns
            ]

            vehicle_data[available_columns].to_excel(
                writer,
                sheet_name=f"차량{vehicle_number}",
                index=False,
            )

        # 관리자 확인용 전체 매칭 결과
        assigned_plan_df.to_excel(
            writer,
            sheet_name="전체매칭",
            index=False,
        )

        # 엑셀 기본 서식
        for worksheet in writer.book.worksheets:
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions

            for column in worksheet.columns:
                max_length = max(
                    len(str(cell.value or ""))
                    for cell in column
                )

                worksheet.column_dimensions[
                    column[0].column_letter
                ].width = min(max(max_length + 3, 12), 32)

    return output.getvalue()

def get_kakao_api_key():
    api_key = load_secret("KAKAO_MOBILITY_REST_API_KEY")

    if api_key:
        return api_key

    try:
        return str(
            st.secrets["KAKAO_MOBILITY_REST_API_KEY"]
        ).strip()
    except Exception:
        return ""

def normalize_station_ids(values):
    return (
        values.astype("string")
        .str.strip()
        .str.replace(r"\.0$", "", regex=True)
    )

def attach_station_coordinates(visit_df, *, stations=None):
    visits = visit_df.copy()

    # 컬럼명 통일
    rename_map = {"대여소_ID": "정류소_ID","대여소명": "정류소명","정류소_위도": "위도","정류소_경도": "경도"}

    for old_name, new_name in rename_map.items():
        if old_name in visits.columns and new_name not in visits.columns:
            visits = visits.rename(columns={old_name: new_name})

    required = ["차량번호","방문순서","방문유형","정류소_ID","정류소명","작업수량"]

    missing = [col for col in required if col not in visits.columns]

    if missing:
        raise ValueError(f"방문 작업 데이터에 필요한 컬럼이 없습니다: {missing}")

    visits["정류소_ID"] = normalize_station_ids(visits["정류소_ID"])

    # 기존 방문 데이터에 좌표가 없거나 비어 있는 경우
    # 정류소 마스터에서 좌표 연결
    need_coordinates = ("위도" not in visits.columns or "경도" not in visits.columns)

    if not need_coordinates:
        need_coordinates = visits[["위도", "경도"]].isna().any().any()

    if need_coordinates:
        visits = visits.drop(columns=["위도", "경도"],errors="ignore")

        stations = load_station_master() if stations is None else stations.copy()

        stations["대여소_ID"] = normalize_station_ids(stations["대여소_ID"])

        stations = stations[["대여소_ID", "위도", "경도"]]

        visits = visits.merge(stations,left_on="정류소_ID",right_on="대여소_ID",how="left")

        visits = visits.drop(columns=["대여소_ID"],errors="ignore")

    if visits[["위도", "경도"]].isna().any().any():
        raise ValueError("정류소 마스터에서 일부 정류소의 좌표를 찾지 못했습니다.")

    visits["위도"] = visits["위도"].astype(float)
    visits["경도"] = visits["경도"].astype(float)

    return visits

def create_kakao_map_html(route_info, vehicle_visits, js_key, *, common_bounds=None, height=440):

    route_points = route_info["route_points"]

    if route_points.empty:
        raise ValueError("표시할 도로 경로 좌표가 없습니다.")

    # 도로 경로 좌표
    route_data = [{"lat": float(row["위도"]),
                   "lng": float(row["경도"])}
                   for _, row in route_points.iterrows()]

    # 방문 정류소 정보
    stops = vehicle_visits.sort_values("방문순서")

    stop_data = []
    for _, row in stops.iterrows():
        quantity = pd.to_numeric(row.get("작업수량", 0), errors="coerce")
        suspect_count = pd.to_numeric(
            row.get("고장 의심 이용 건수(건)", 0), errors="coerce"
        )
        stop_data.append({
            "order": int(row["방문순서"]),
            "type": str(row["방문유형"]),
            "name": str(row["정류소명"]),
            "quantity": int(quantity) if pd.notna(quantity) else None,
            "extra": str(row.get("작업설명", "") or ""),
            "suspectCount": int(suspect_count) if pd.notna(suspect_count) else 0,
            "lat": float(row["위도"]),
            "lng": float(row["경도"]),
        })

    # JavaScript에 안전하게 전달
    route_json = json.dumps(route_data, ensure_ascii=False).replace("<", "\\u003c")

    stop_json = json.dumps(stop_data, ensure_ascii=False).replace("<", "\\u003c")
    bounds_json = json.dumps(common_bounds)

    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">

        <style>
            html, body {margin: 0;padding: 0;
            width: 100%;height: 100%;
            }

            #map-wrap {
                position: relative;
                width: 100%;
                height: __MAP_HEIGHT__px;
            }

            #map {
                width: 100%;
                height: __MAP_HEIGHT__px;
                border-radius: 8px;
            }

            #map-status {
                position: absolute;
                z-index: 10;
                top: 10px;
                left: 10px;
                padding: 6px 10px;
                background: white;
                border-radius: 5px;
                font-size: 12px;
                color: #555;
            }
        </style>

        <script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=__JS_KEY__&autoload=false" onerror="window.kakaoSdkLoadError = true;">
</script>
    </head>

    <body>

        <div id="map-wrap">
            <div id="map-status">카카오 지도 로딩 중...</div>
            <div id="map"></div>
        </div>

        <script>
            const routeData = __ROUTE_DATA__;
            const stopData = __STOP_DATA__;
            const commonBounds = __COMMON_BOUNDS__;

            const statusBox = document.getElementById("map-status");

            if (window.kakaoSdkLoadError || !window.kakao || !window.kakao.maps) {
                statusBox.textContent = "SDK 로딩 실패 | 현재 도메인: " + window.location.origin + " | 호출 경로: " + document.referrer;

            } else {

                kakao.maps.load(function() {

                    try {

                        const center = commonBounds
                            ? new kakao.maps.LatLng((commonBounds[0] + commonBounds[2]) / 2, (commonBounds[1] + commonBounds[3]) / 2)
                            : new kakao.maps.LatLng(routeData[0].lat, routeData[0].lng);

                        const map = new kakao.maps.Map(
                            document.getElementById("map"),
                            {
                                center: center,
                                level: 5
                            }
                        );

                        const bounds = new kakao.maps.LatLngBounds();

                        // 실제 도로 경로
                        const roadPath = routeData.map(function(point) {

                            const position = new kakao.maps.LatLng(
                                point.lat,
                                point.lng
                            );

                            bounds.extend(position);

                            return position;
                        });

                        if (!__MARKERS_ONLY__ && roadPath.length > 1) {

                            new kakao.maps.Polyline({
                                map: map,
                                path: roadPath,
                                strokeWeight: 5,
                                strokeColor: "#2563EB",
                                strokeOpacity: 0.85,
                                strokeStyle: "solid"
                            });
                        }

                        // 정류소 마커 및 방문 순서
                        stopData.forEach(function(stop) {

                            const position = new kakao.maps.LatLng(
                                stop.lat,
                                stop.lng
                            );

                            bounds.extend(position);

                            const marker = new kakao.maps.Marker({
                                map: map,
                                position: position,
                                clickable: true,
                                title: stop.order + ". " + stop.name
                            });

                            // 방문 순서 번호 표시
                            const badge = document.createElement("div");

                            badge.textContent = String(stop.order);

                            const badgeColor = (stop.type.indexOf("점검") >= 0 || stop.suspectCount > 0)
                                ? "#2563EB"
                                : (stop.type === "수거" ? "#EA580C" : "#16A34A");

                            badge.style.cssText = `
                                width: 25px;
                                height: 25px;
                                border-radius: 50%;
                                background: ${badgeColor};
                                color: white;
                                border: 2px solid white;
                                display: flex;
                                align-items: center;
                                justify-content: center;
                                font-size: 12px;
                                font-weight: bold;
                                box-shadow: 0 1px 4px rgba(0,0,0,0.4);
                                cursor: pointer;
                            `;

                            // 마우스를 올리거나 클릭할 수 있도록 방문 번호 배지에도 제목을 지정한다.
                            badge.title = stop.order + ". " + stop.name;

                            const infoContent = document.createElement("div");
                            infoContent.style.cssText = `
                                padding: 10px 14px;
                                min-width: 150px;
                                font-size: 12px;
                                line-height: 1.7;
                            `;
                            let detailText = stop.order + ". " + stop.name + " / " + stop.type;
                            if (stop.quantity !== null && stop.type.indexOf("점검") < 0) {
                                detailText += " / " + stop.quantity + "대";
                            }
                            if (stop.extra) {
                                detailText += " / " + stop.extra;
                            }
                            if (stop.suspectCount > 0) {
                                detailText += " (고장 의심 이용 " + stop.suspectCount + "건)";
                            }
                            infoContent.textContent = detailText;

                            const infoWindow = new kakao.maps.InfoWindow({
                                content: infoContent,
                                removable: true
                            });

                            // 기본 마커: hover 시 표시, 클릭 시에도 동일한 정보창 표시.
                            kakao.maps.event.addListener(marker, "mouseover", function() {
                                infoWindow.open(map, marker);
                            });
                            kakao.maps.event.addListener(marker, "mouseout", function() {
                                infoWindow.close();
                            });
                            kakao.maps.event.addListener(marker, "click", function() {
                                infoWindow.open(map, marker);
                            });

                            // 방문 번호 배지가 마커 위를 덮으므로 배지에도 같은 이벤트를 연결한다.
                            badge.addEventListener("mouseenter", function() {
                                infoWindow.open(map, marker);
                            });
                            badge.addEventListener("mouseleave", function() {
                                infoWindow.close();
                            });
                            badge.addEventListener("click", function(event) {
                                event.stopPropagation();
                                infoWindow.open(map, marker);
                            });

                            new kakao.maps.CustomOverlay({
                                map: map,
                                position: position,
                                content: badge,
                                yAnchor: 1.5,
                                zIndex: 10
                            });
                        });

                        // 전체 도로 경로가 보이도록 지도 범위 설정
                        const initialBounds = commonBounds ? new kakao.maps.LatLngBounds(
                            new kakao.maps.LatLng(commonBounds[0], commonBounds[1]),
                            new kakao.maps.LatLng(commonBounds[2], commonBounds[3])
                        ) : bounds;
                        map.setBounds(initialBounds);

                        statusBox.style.display = "none";

                    } catch (error) {

                        statusBox.textContent =
                            "지도 표시 오류: " + error.message;
                    }
                });
            }
        </script>

    </body>
    </html>
    """

    html = html.replace("__MAP_HEIGHT__", str(int(height)))
    html = html.replace("__JS_KEY__",escape(js_key, quote=True))

    html = html.replace("__ROUTE_DATA__", route_json)
    html = html.replace("__STOP_DATA__", stop_json)
    html = html.replace("__COMMON_BOUNDS__", bounds_json)
    html = html.replace("__MARKERS_ONLY__", json.dumps(bool(route_info.get("marker_only"))))

    return html

def build_vehicle_routes(visit_df):
    """차량별 방문 순서로 카카오모빌리티 도로 경로를 조회한다."""
    api_key = get_kakao_api_key()
    route_results = {}
    route_errors = {}

    for vehicle_number in [1, 2]:
        vehicle_visits = visit_df[
            visit_df["차량번호"] == vehicle_number
        ].copy()

        if vehicle_visits.empty:
            route_errors[vehicle_number] = "배정된 작업이 없습니다."
            continue

        if len(vehicle_visits) == 1:
            route_results[vehicle_number] = {
                "route_points": vehicle_visits[["위도", "경도"]].rename(
                    columns={"위도": "위도", "경도": "경도"}
                ).copy(),
                "distance_m": None,
                "duration_sec": None,
                "marker_only": True,
            }
            continue

        if not api_key:
            route_errors[vehicle_number] = (
                "카카오모빌리티 REST API 키가 설정되지 않았습니다. "
                ".streamlit/secrets.toml을 확인해 주세요."
            )
            continue

        try:
            route_results[vehicle_number] = get_vehicle_route(
                vehicle_visits,
                api_key=api_key,
                priority="RECOMMEND",
            )
        except Exception as error:
            route_errors[vehicle_number] = str(error)

    return route_results, route_errors
