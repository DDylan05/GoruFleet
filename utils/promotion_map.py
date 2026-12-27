"""Shared Kakao promotion-transfer map for both live and advance simulations."""

import json
from html import escape

import pandas as pd
import streamlit as st

from utils.relocation_planner import load_station_master
from utils.project_secrets import load_secret


def get_kakao_map_js_key() -> str:
    """환경 변수 또는 Streamlit secrets에서 카카오 지도 JavaScript 키를 읽는다."""
    js_key = load_secret("KAKAO_MAP_JAVASCRIPT_KEY")
    if js_key:
        return js_key

    try:
        return str(st.secrets["KAKAO_MAP_JAVASCRIPT_KEY"]).strip()
    except Exception:
        return ""

def normalize_station_ids(values: pd.Series) -> pd.Series:
    """정류소 ID를 문자열로 통일하고 CSV의 소수점 표기를 제거한다."""
    return values.astype("string").str.strip().str.replace(r"\.0$", "", regex=True)

def build_promotion_transfer_map_data(transfer_data: pd.DataFrame) -> tuple[list[dict], list[dict]]:
    """이동 계획의 공급·수요 정류소를 마스터 좌표에 연결해 지도 데이터로 변환한다."""
    required = ["공급정류소", "수요정류소", "기대이동량", "직선거리_km"]
    missing = [column for column in required if column not in transfer_data.columns]
    if missing:
        raise ValueError(f"지도 생성에 필요한 이동 계획 컬럼이 없습니다: {missing}")

    station_data = load_station_master().copy()
    station_data["대여소_ID"] = normalize_station_ids(station_data["대여소_ID"])
    station_data = station_data.set_index("대여소_ID")

    plan = transfer_data.copy()
    plan["공급정류소"] = normalize_station_ids(plan["공급정류소"])
    plan["수요정류소"] = normalize_station_ids(plan["수요정류소"])
    plan["기대이동량"] = pd.to_numeric(plan["기대이동량"], errors="coerce").fillna(0)
    plan["직선거리_km"] = pd.to_numeric(plan["직선거리_km"], errors="coerce")

    if "가상이동량" in plan.columns:
        plan["가상이동량"] = pd.to_numeric(plan["가상이동량"], errors="coerce").fillna(0)
    else:
        plan["가상이동량"] = 0

    station_columns = {
        "대여소명": "명",
        "위도": "위도",
        "경도": "경도",
    }
    for role, id_column in (("공급", "공급정류소"), ("수요", "수요정류소")):
        role_station_data = station_data.rename(
            columns={column: f"{role}_{suffix}" for column, suffix in station_columns.items()}
        )
        plan = plan.join(role_station_data, on=id_column)

    coordinate_columns = ["공급_위도", "공급_경도", "수요_위도", "수요_경도"]
    for column in coordinate_columns:
        plan[column] = pd.to_numeric(plan[column], errors="coerce")

    valid_plan = plan.dropna(subset=coordinate_columns).copy()
    if valid_plan.empty:
        raise ValueError("선택 시간의 이동 계획에 지도에 표시할 수 있는 정류소 좌표가 없습니다.")
    if len(valid_plan) != len(plan):
        missing_count = len(plan) - len(valid_plan)
        raise ValueError(
            f"정류소 마스터에서 좌표를 찾지 못한 이동 계획이 {missing_count}건 있습니다. "
            "일부 연결만 표시하지 않도록 지도를 생략합니다."
        )

    markers_by_id: dict[str, dict] = {}

    def add_marker(row: pd.Series, role: str) -> None:
        station_id = str(row[f"{role}정류소"])
        marker = markers_by_id.setdefault(station_id, {
            "id": station_id,
            "name": str(row[f"{role}_명"]),
            "lat": float(row[f"{role}_위도"]),
            "lng": float(row[f"{role}_경도"]),
            "roles": set(),
            "expected_supply": 0.0,
            "expected_demand": 0.0,
            "simulated_supply": 0.0,
            "simulated_demand": 0.0,
        })
        marker["roles"].add(role)
        marker[f"expected_{'supply' if role == '공급' else 'demand'}"] += float(row["기대이동량"])
        marker[f"simulated_{'supply' if role == '공급' else 'demand'}"] += float(row["가상이동량"])

    pairs = []
    for _, row in valid_plan.iterrows():
        add_marker(row, "공급")
        add_marker(row, "수요")
        pairs.append({
            "source_id": str(row["공급정류소"]),
            "target_id": str(row["수요정류소"]),
            "source_name": str(row["공급_명"]),
            "target_name": str(row["수요_명"]),
            "expected_moves": float(row["기대이동량"]),
            "distance_km": float(row["직선거리_km"]) if pd.notna(row["직선거리_km"]) else None,
            "source_lat": float(row["공급_위도"]),
            "source_lng": float(row["공급_경도"]),
            "target_lat": float(row["수요_위도"]),
            "target_lng": float(row["수요_경도"]),
        })

    markers = []
    for marker in markers_by_id.values():
        roles = marker.pop("roles")
        # 공급·수요 겸용 색상은 사용하지 않는다. 중복 역할이 발생하면 공급 마커를 우선한다.
        role_label = "공급" if "공급" in roles else "수요"
        expected_total = marker["expected_supply"] + marker["expected_demand"]
        marker.update({
            "role_label": role_label,
            "expected_total": expected_total,
        })
        markers.append(marker)

    return markers, pairs

def create_promotion_kakao_map_html(transfer_data: pd.DataFrame, js_key: str) -> str:
    """공급·수요 정류소와 정류소 간 기대 이동 관계를 표시하는 카카오 지도를 만든다."""
    markers, pairs = build_promotion_transfer_map_data(transfer_data)
    marker_json = json.dumps(markers, ensure_ascii=False).replace("<", "\\u003c")
    pair_json = json.dumps(pairs, ensure_ascii=False).replace("<", "\\u003c")

    html = r"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            html, body { margin: 0; padding: 0; width: 100%; height: 100%; }
            #map-wrap { position: relative; width: 100%; height: 500px; }
            #map { width: 100%; height: 500px; border-radius: 8px; }
            #map-status {
                display: none; position: absolute; z-index: 10; top: 10px; left: 10px;
                padding: 6px 10px; background: white; border-radius: 5px;
                font-size: 12px; color: #B42318;
            }
            #map-legend {
                position: absolute; z-index: 10; top: 10px; right: 10px;
                display: grid; grid-template-columns: auto auto; gap: 6px 10px;
                padding: 8px 10px; background: rgba(255, 255, 255, 0.94);
                border: 1px solid rgba(100, 116, 139, 0.22); border-radius: 7px;
                box-shadow: 0 1px 4px rgba(15, 23, 42, 0.12);
                font-size: 11px; line-height: 1.2; color: #334155;
            }
            .legend-item { display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
            .legend-dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; flex: 0 0 9px; }
            .legend-line { width: 17px; border-top: 2px dashed #64748B; display: inline-block; flex: 0 0 17px; }
            .station-info {
                padding: 8px 11px; min-width: 150px;
                font-size: 12px; line-height: 1.55; color: #222;
                white-space: nowrap;
            }
        </style>
        <script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=__JS_KEY__&autoload=false" onerror="window.kakaoSdkLoadError = true;"></script>
    </head>
    <body>
        <div id="map-wrap">
            <div id="map-status" role="status" aria-live="polite"></div>
            <div id="map-legend" aria-label="지도 범례">
                <span class="legend-item"><span class="legend-dot" style="background:#2563EB;"></span>공급</span>
                <span class="legend-item"><span class="legend-dot" style="background:#DC5A4A;"></span>수요</span>
                <span class="legend-item"><span class="legend-line"></span>매칭</span>
            </div>
            <div id="map"></div>
        </div>
        <script>
            const markerData = __MARKER_DATA__;
            const pairData = __PAIR_DATA__;
            const statusBox = document.getElementById("map-status");

            function showMapError(message) {
                statusBox.textContent = message;
                statusBox.style.display = "block";
            }

            if (window.kakaoSdkLoadError || !window.kakao || !window.kakao.maps) {
                showMapError("카카오 지도 SDK를 불러오지 못했습니다.");
            } else {
                kakao.maps.load(function() {
                    try {
                        const first = markerData[0];
                        const map = new kakao.maps.Map(document.getElementById("map"), {
                            center: new kakao.maps.LatLng(first.lat, first.lng),
                            level: 6
                        });
                        const bounds = new kakao.maps.LatLngBounds();
                        const markerById = {};

                        markerData.forEach(function(item) {
                            const position = new kakao.maps.LatLng(item.lat, item.lng);
                            bounds.extend(position);

                            const markerColor = item.role_label === "공급" ? "#2563EB" : "#DC5A4A";
                            const markerSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20"><circle cx="10" cy="10" r="7" fill="' + markerColor + '" stroke="#FFFFFF" stroke-width="2"/></svg>';
                            const markerImage = new kakao.maps.MarkerImage(
                                "data:image/svg+xml;charset=utf-8," + encodeURIComponent(markerSvg),
                                new kakao.maps.Size(20, 20),
                                { offset: new kakao.maps.Point(10, 10) }
                            );
                            const marker = new kakao.maps.Marker({
                                map: map, position: position, clickable: true,
                                image: markerImage,
                                title: item.name + " " + item.role_label
                            });
                            markerById[item.id] = marker;

                            const infoContent = document.createElement("div");
                            infoContent.className = "station-info";
                            const infoTitle = document.createElement("strong");
                            infoTitle.textContent = item.name + " " + item.role_label;
                            const infoDetail = document.createElement("div");
                            infoDetail.textContent = "기대 이동량: " + item.expected_total.toFixed(1) + "대";
                            infoContent.appendChild(infoTitle);
                            infoContent.appendChild(infoDetail);

                            const infoWindow = new kakao.maps.InfoWindow({ content: infoContent });
                            const openInfo = function() { infoWindow.open(map, marker); };
                            const closeInfo = function() { infoWindow.close(); };
                            kakao.maps.event.addListener(marker, "mouseover", openInfo);
                            kakao.maps.event.addListener(marker, "mouseout", closeInfo);
                            kakao.maps.event.addListener(marker, "click", openInfo);
                        });

                        pairData.forEach(function(pair) {
                            const sourcePosition = new kakao.maps.LatLng(pair.source_lat, pair.source_lng);
                            const targetPosition = new kakao.maps.LatLng(pair.target_lat, pair.target_lng);
                            const line = new kakao.maps.Polyline({
                                map: map, path: [sourcePosition, targetPosition],
                                strokeWeight: 3, strokeColor: "#64748B",
                                strokeOpacity: 0.65, strokeStyle: "shortdash"
                            });
                            const pairInfoContent = document.createElement("div");
                            pairInfoContent.className = "station-info";
                            const pairInfoTitle = document.createElement("strong");
                            pairInfoTitle.textContent = pair.source_name + " → " + pair.target_name;
                            const pairInfoDetail = document.createElement("div");
                            pairInfoDetail.textContent = "기대 이동량 " + pair.expected_moves.toFixed(1) + "대 · 직선거리 " +
                                (pair.distance_km === null ? "정보 없음" : pair.distance_km.toFixed(2) + "km");
                            pairInfoContent.appendChild(pairInfoTitle);
                            pairInfoContent.appendChild(pairInfoDetail);
                            const lineInfo = new kakao.maps.InfoWindow({ content: pairInfoContent });
                            kakao.maps.event.addListener(line, "mouseover", function() {
                                lineInfo.open(map, markerById[pair.source_id]);
                            });
                            kakao.maps.event.addListener(line, "mouseout", function() {
                                lineInfo.close();
                            });
                            kakao.maps.event.addListener(line, "click", function() {
                                lineInfo.open(map, markerById[pair.source_id]);
                            });
                        });

                        map.setBounds(bounds);
                        statusBox.style.display = "none";
                    } catch (error) {
                        showMapError("지도 표시 오류: " + error.message);
                    }
                });
            }
        </script>
    </body>
    </html>
    """

    html = html.replace("__JS_KEY__", escape(js_key, quote=True))
    html = html.replace("__MARKER_DATA__", marker_json)
    html = html.replace("__PAIR_DATA__", pair_json)
    return html
