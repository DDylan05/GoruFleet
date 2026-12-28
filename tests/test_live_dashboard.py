import unittest
from io import BytesIO
from datetime import datetime, timedelta
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest

from utils import live_analysis, live_refresh
from utils.kma_weather import KST
from utils.live_display_history import read_day_records, rolling_chart_forecast
from utils.live_views import daily_demand_chart_data, hourly_usage, live_weather_context, station_label, usage_slot_counts, usage_figure, weather_figure
from utils.promotion_simulator import load_current_promotion_settings
from utils.relocation_route_ui import create_work_order_excel


APP = Path(__file__).resolve().parents[1] / "app.py"


class LiveDashboardTests(unittest.TestCase):
    def setUp(self):
        st.cache_data.clear()
        st.cache_resource.clear()
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.day = datetime.now(KST).date() - timedelta(days=1)
        stamp = pd.Timestamp(self.day, tz="Asia/Seoul") + pd.Timedelta(hours=9, minutes=30)
        older = self.day - timedelta(days=1)
        self.live = {
            "slots": pd.DataFrame([(self.day, 8, "success", stamp), (older, 8, "success", stamp)],
                                  columns=["day", "hour", "status", "updated_at"]),
            "events": pd.DataFrame([(self.day, 8, "ST-A", 5, 2, stamp), (older, 8, "ST-A", 3, 1, stamp)],
                                   columns=["day", "hour", "station_id", "rent", "return", "updated_at"]),
            "stock": pd.DataFrame([
                (stamp - pd.Timedelta(days=1), "ST-A", 7), (stamp - pd.Timedelta(days=1), "ST-B", 7),
                (stamp - pd.Timedelta(minutes=10), "ST-1069", 50), (stamp, "ST-A", 30), (stamp, "ST-B", 0),
            ], columns=["observed_at", "station_id", "bike_count"]),
        }
        stations = ["ST-A", "ST-B", "ST-1069"]
        master = pd.DataFrame({"대여소_ID": stations, "대여소명": ["A", "B", "ST-1069"],
                               "위도": [37.55, 37.562, 37.551], "경도": [126.8] * 3})
        prediction = pd.DataFrame({"기준_날짜": [self.day] * 3, "기준_시간대": [9] * 3, "대여소_ID": stations,
                                    "대여예측건수": [4, 4, 1], "반납예측건수": [0, 0, 1]})
        prediction.to_csv(self.directory / f"demand_forecast_{self.day:%Y%m%d}.csv", index=False)
        weather = pd.DataFrame({"observed_at": [stamp.floor("h")], "received_at": [stamp],
                                "rain_start_at": [stamp.floor("h") - pd.Timedelta(hours=1)],
                                "기온": [4.0], "강수량": [0.0], "풍속": [1.0], "습도": [55.0]})
        self.reader = self.enterContext(patch("utils.live_analysis.read_dashboard_window", return_value=self.live))
        self.enterContext(patch("utils.live_analysis.load_neon_database_url", return_value="FIXTURE"))
        self.enterContext(patch("utils.live_analysis.read_dashboard_weather", return_value=weather))
        self.enterContext(patch("utils.live_analysis.load_gangseo_ids", return_value=set(stations)))
        self.enterContext(patch("utils.live_analysis.load_station_master", return_value=master))
        self.enterContext(patch("utils.demand_predictor.WEATHER_PREDICTION_DIR", self.directory))
        self.enterContext(patch("utils.live_views.get_kakao_map_js_key", return_value=""))
        self.enterContext(patch("utils.live_views.load_current_aws_weather", return_value=None))
        self.enterContext(patch("utils.live_views._stored_chart_weather", return_value=pd.DataFrame()))
        settings = load_current_promotion_settings()
        settings["participation_rates"] = dict.fromkeys((1, 2, 3), 0.0)
        self.enterContext(patch("utils.live_inventory.load_current_promotion_settings", return_value=settings))

    def test_navigation_shares_one_analysis_and_history_does_not_change_it(self):
        app = AppTest.from_file(APP, default_timeout=10).run()
        self.assertFalse(app.exception)
        self.assertEqual([node.proto.label for node in app.sidebar if node.type == "page_link"], [
            "운영 대시보드", "운영 상세 현황", "운영 이력 분석", "프로모션 시뮬레이션",
            "직접 재배치 계획", "AI 운영 진단 보고서", "시스템 설정",
        ])
        metrics = {item.label: item.value for item in app.metric}
        self.assertNotIn("현재 시각(KST)", metrics)
        self.assertEqual(app.selectbox(key="live_dashboard_basis_hour").options[0], "09:00")
        for label in ("공급 부족 정류소", "공급 과잉 정류소", "적정 정류소", "예상 미충족 대여 수요"):
            self.assertTrue(any(label in item.value for item in app.markdown))
        self.assertFalse(any("재고 미확인" in item.value or "강서 AWS" in item.value for item in app.caption))
        self.assertFalse(any(item.label == "데이터 갱신 상세" for item in app.get("expander")))
        self.assertEqual([item.value for item in app.subheader][:4], [
            "정류소 현황 지도", "우선 확인 정류소", "시간대별 이용 실적 및 예측", "시간대별 기상 변화",
        ])
        self.assertFalse(any(item.value == "운영 판단과 대응 방안" for item in app.subheader))
        self.assertNotIn("조치 전 부족량", metrics)
        self.assertTrue(app.get("plotly_chart"))

        app.switch_page("pages/settings.py").run()
        self.assertFalse(app.exception)
        details = next(item for item in app.get("expander") if item.label == "데이터 갱신 상세")
        self.assertTrue(any("기준일 원본 이용 이력 저장 1/24시간대" in item.value for item in details.caption))
        self.assertIn("이용 실적 최종 저장", details.dataframe[0].value["항목"].tolist())

        app.switch_page("pages/live_details.py").run()
        self.assertFalse(app.exception)
        self.assertEqual([item.label for item in app.tabs], ["전체 운영 추이", "정류소별 운영 현황", "정류소별 상세 분석"])
        self.assertFalse({"재고 수집 시각", "현재 시각(KST)"} & {item.label for item in app.metric})
        self.assertIn("재고 수집", app.button(key="refresh_live_analysis").proto.help)
        self.assertEqual(app.selectbox(key="live_details_basis_day").options[0], str(self.day))
        self.assertIn("ST-1069", app.selectbox(key="live_detail_station").options)
        self.assertNotIn("ST-1069 · ST-1069", app.selectbox(key="live_detail_station").options)
        self.assertTrue(any(item.label == "재고 범위 산출 근거 확인" for item in app.get("expander")))
        self.assertFalse(any(item.label == "시간대별 이용량 표" for item in app.get("expander")))
        evidence = next(item.value for item in app.dataframe if "범위 산출 상태" in item.value)
        self.assertEqual(evidence["시간"].tolist(), [f"{h:02d}:00" for h in range(24)])
        self.assertTrue(pd.isna(evidence.at[0, "적정 하한(대)"]))
        self.assertTrue(pd.notna(evidence.at[9, "적정 하한(대)"]))
        summary = next(item.value for item in app.dataframe if "시각" in item.value)
        self.assertEqual(summary.at[0, "시각"], f"{self.day:%y-%m-%d} 00:00")
        self.assertEqual(app.selectbox(key="live_recent_window").options, ["최근 2시간", "최근 3시간"])
        app.selectbox(key="live_recent_window").set_value(2).run()
        self.assertFalse(app.exception)
        app.text_input(key="live_station_search").set_value("ST-A").run()
        table = next(item.value for item in app.dataframe if "정류소" in item.value.columns)
        self.assertEqual(table["정류소"].tolist(), ["ST-A A"])
        self.assertNotIn("대여소_ID", table.columns)
        app.selectbox(key="live_detail_station").select("ST-1069").run()
        self.assertTrue(any("최신 재고 미확인" in item.value for item in app.info))
        app.selectbox(key="live_detail_station").select("ST-B").run()
        self.assertEqual({item.label: item.value for item in app.metric}["관측 재고"], "0대")

        app.switch_page("pages/live_promotion.py").run()
        app.radio(key="live_promotion_stage_widget").set_value(2).run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("plotly_chart")), 4)
        self.assertTrue(any("적용값" in table.value for table in app.dataframe))
        app.button(key="confirm_promotion").click().run()
        app.button(key="apply_promotion").click().run()
        app.button(key="stay_promotion").click().run()
        app.switch_page("pages/live_relocation.py").run()
        self.assertFalse(app.exception)
        self.assertTrue(any("적용 시나리오: 2단계" in item.value for item in app.caption))
        route_fixture = {"distance_m": 1350, "duration_sec": 180,
                         "route_points": pd.DataFrame({"위도": [37.55, 37.56], "경도": [126.8, 126.8]})}
        with patch("utils.relocation_route_ui.get_kakao_api_key", return_value="FIXTURE"), patch(
            "utils.relocation_route_ui.get_vehicle_route", return_value=route_fixture,
        ) as route:
            app.button(key="live_route_request").click().run()
            self.assertFalse(app.exception)
            route.assert_called_once()
            summary = next(item.value for item in app.caption if "도로 경로 1.4km" in item.value)
            self.assertIn("작업 묶음", summary)
            self.assertIn("이동 예정량", summary)
            self.assertIn("방문", summary)
            self.assertNotIn("분", summary)
            self.assertFalse(any("작업 배정 차량" in item.value for item in app.caption))

        with patch("utils.live_dashboard_data.read_dashboard_window", return_value=self.live) as historical, patch(
            "utils.live_operations.load_neon_database_url", return_value="FIXTURE",
        ):
            app.switch_page("pages/live_history.py").run()
            app.selectbox(key="history_primary_day").select(self.day - timedelta(days=1)).run()
            self.assertFalse(app.exception)
            self.assertTrue(any("실제 대여량 차이" in item.value and "border-top: 4px solid #E45756" in item.value
                                for item in app.markdown))
            self.assertTrue(any("조회일 3건" in item.value for item in app.caption))
            self.assertNotIn("재고 관측 시각", app.dataframe[0].value)
            historical.assert_called_once()
        app.switch_page("pages/live_dashboard.py").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key="live_dashboard_basis_day").options[0], str(self.day))
        with patch("utils.operations_assistant._stream_nvidia") as llm:
            app.switch_page("pages/ai_report.py").run()
            self.assertFalse(app.exception)
            self.assertFalse(any(r.label == "분석 범위" for r in app.radio))
            self.assertEqual(app.selectbox(key="ai_report_date_select").value, self.day)
            self.assertEqual(app.selectbox(key="ai_report_rolling_reference_hour").value, 9)
            app.button(key="generate_live_report")
            llm.assert_not_called()
        self.reader.assert_called_once()

    def test_archived_hour_is_shared_and_cannot_apply_a_promotion(self):
        app = AppTest.from_file(APP, default_timeout=15).run()
        latest = live_analysis.load_live_analysis(datetime.now(KST))
        past = replace(latest, reference_at=latest.reference_at - pd.Timedelta(hours=1),
                       observed_at=latest.observed_at - pd.Timedelta(hours=1))
        # A saved generation at 08:00 is selectable without loading its data during enumeration.
        with patch("utils.live_views.report_publications", return_value={(self.day, 8): object()}), patch(
            "utils.live_views.archived_analysis", return_value=past,
        ):
            app.switch_page("pages/live_promotion.py").run()
            app.radio(key="live_promotion_stage_widget").set_value(2).run()
            app.button(key="confirm_promotion").click().run()
            app.button(key="apply_promotion").click().run()
            app.button(key="stay_promotion").click().run()
            app.switch_page("pages/live_dashboard.py").run()
            app.selectbox(key="live_dashboard_basis_hour").set_value(8).run()
            self.assertFalse(app.exception)
            app.switch_page("pages/live_details.py").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.selectbox(key="live_details_basis_hour").value, 8)
            app.switch_page("pages/live_promotion.py").run()
            self.assertFalse(app.exception)
            self.assertTrue(app.button(key="confirm_promotion").disabled)
            self.assertEqual(app.radio(key="live_promotion_stage_widget").value, 3)
            app.switch_page("pages/ai_report.py").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.selectbox(key="ai_report_rolling_reference_hour").value, 8)
            self.assertEqual(app.selectbox(key="ai_report_stage_select").value, 3)
            app.switch_page("pages/live_promotion.py").run()
            app.button(key="refresh_live_analysis").click().run()
            self.assertEqual(app.selectbox(key="live_promotion_basis_hour").value, 9)
            self.assertFalse(app.exception)
            self.assertFalse(app.button(key="confirm_promotion").disabled)

    def test_reused_day_ahead_rows_never_enter_the_rolling_series(self):
        folder = self.directory / "stock-fixture"
        folder.mkdir()
        stock_at = self.live["stock"]["observed_at"].max()
        publication = live_refresh.Publication(folder, 1, stock_at, stock_at)
        prediction = pd.DataFrame({
            "대여소_ID": ["ST-A", "ST-A"], "기준_시간대": [9, 10],
            "대여예측건수": [4, 5], "반납예측건수": [1, 2],
        })
        audit = prediction.assign(forecast_origin=["baseline", "updated"])
        path = publication.forecast_path
        analysis = replace(live_analysis.load_live_analysis(datetime.now(KST)), publication=publication,
                           prediction=prediction)
        audit.to_csv(path.with_name(f"{path.stem}_audit.csv"), index=False)

        self.assertEqual(rolling_chart_forecast(analysis)["기준_시간대"].tolist(), [10])

    def test_assistant_receives_selected_weather_with_operator_question(self):
        app = AppTest.from_file(APP, default_timeout=15).run()
        with patch("utils.operations_assistant.OpenAI", object()), patch(
            "utils.operations_assistant._get_config", return_value="FIXTURE",
        ), patch("utils.operations_assistant._stream_nvidia", return_value=iter(["09시 강서 AWS 관측 기온은 4°C입니다."])) as model:
            app.button(key="open_operations_assistant_live_dashboard").click().run()
            self.assertFalse(app.exception)
            app.button(key="ops_assistant_prompt_live_dashboard_2").click().run()
            self.assertFalse(app.exception)
            model.assert_called_once()
            system, question = model.call_args.args[0]
            self.assertIn('"기온(°C)": 4.0', system["content"])
            self.assertIn('"강수량(mm)": 0.0', system["content"])
            self.assertIn("단정하지 않는다", system["content"])
            self.assertIn("실측 기상", question["content"])
            app.button(key="assistant_close").click().run()
            self.assertFalse(app.session_state["assistant_open"])
            self.assertTrue(app.session_state["operations_assistant_history"])

    def test_station_labels_preserve_ids_and_parentheses(self):
        labels = {"ST-1062": "1150. 송정역 1번출구 (ST-1062)", "ST-B": "B (동문)"}
        self.assertEqual(station_label("ST-1062", labels), "ST-1062 송정역 1번 출구")
        self.assertEqual(station_label("ST-B", labels), "ST-B B (동문)")

    def test_vehicle_selection_updates_jobs_routes_and_export(self):
        app = AppTest.from_file(APP, default_timeout=15).run()
        app.switch_page("pages/live_relocation.py").run()
        self.assertFalse(app.exception)
        app.radio(key="live_vehicle_selector").set_value(2).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("배정된 작업이 없습니다" in item.value for item in app.info))
        with (
            patch("streamlit.data_editor", side_effect=lambda table, **kwargs: table.assign(선정=True)),
            patch("utils.relocation_route_ui.build_vehicle_routes", return_value=({}, {})) as routes,
            patch("utils.relocation_route_ui.create_work_order_excel", wraps=create_work_order_excel) as export,
        ):
            app.button(key="live_apply_assignments").click().run()
            self.assertFalse(app.exception)
            visits = routes.call_args.args[0]
            self.assertEqual(visits["차량번호"].tolist(), [2, 2])
            plan, exported_visits = export.call_args.args
            pd.testing.assert_frame_equal(exported_visits, visits)
            self.assertEqual(plan["차량번호"].tolist(), [2])
            book = BytesIO(create_work_order_excel(plan, exported_visits))
            self.assertTrue(pd.read_excel(book, sheet_name="차량1").empty)
            self.assertEqual(pd.read_excel(book, sheet_name="차량2")["작업수량"].tolist(), visits["작업수량"].tolist())
        with patch("utils.relocation_route_ui.build_vehicle_routes", return_value=({}, {})) as routes:
            app.button(key="live_restore_assignments").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(routes.call_args.args[0]["차량번호"].tolist(), [1, 1])

    def test_archived_forecasts_require_matching_hour_and_original_cutoff(self):
        day = pd.Timestamp(self.day)
        times = pd.date_range(day.tz_localize(KST), periods=24, freq="h")
        cutoff = times[9] + timedelta(minutes=20)
        forecast = self.directory / f"demand_forecast_{self.day:%Y%m%d}.csv"
        frame = pd.DataFrame({"기준_날짜": self.day, "대여소_ID": "ST-A", "기준_시간대": [6, 7, 8, 9],
                              "대여예측건수": [6, 7, 8, 9], "반납예측건수": [0, 0, 0, 0]})
        frame.to_csv(forecast, index=False)
        audit = frame.assign(target_at=times[[6, 7, 8, 9]], as_of=[times[7], times[7], cutoff, cutoff],
                             weather_issued_at=times[6], weather_received_at=times[6], 기온=1., 강수량=0.)
        audit.to_csv(forecast.with_name(f"{forecast.stem}_audit.csv"), index=False)
        earlier, weather, states = read_day_records(day, cutoff, None, 9)
        self.assertEqual(earlier["기준_시간대"].tolist(), [7])
        self.assertEqual(earlier["반납예측건수"].tolist(), [0])
        self.assertEqual(weather["기준_시간대"].tolist(), [7, 9])
        self.assertTrue(states.empty)

    def test_refresh_failure_keeps_last_successful_analysis(self):
        app = AppTest.from_file(APP, default_timeout=10).run()
        self.assertFalse(app.exception)
        self.reader.side_effect = OSError("Neon unavailable")
        app.button(key="refresh_live_analysis").click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any("마지막 정상 분석" in item.value for item in app.warning))
        self.assertTrue(any("공급 부족 정류소" in item.value for item in app.markdown))
        self.assertEqual(self.reader.call_count, 2)

    def test_local_publication_feeds_live_pages_with_the_same_frozen_snapshot(self):
        stock_at = self.live["stock"]["observed_at"].max().to_pydatetime()
        cutoff = stock_at + timedelta(minutes=2)
        forecast = self.directory / f"demand_forecast_{self.day:%Y%m%d}.csv"

        def predict(_day, *, as_of, output_dir, database_url):
            self.assertEqual(as_of, cutoff)
            (output_dir / forecast.name).write_bytes(forecast.read_bytes())
            return type("PredictionFixture", (), {"forecast": pd.read_csv(forecast)})()

        with (
            patch("utils.live_refresh.load_neon_database_url", return_value="dbname=fixture"),
            patch("utils.live_refresh._latest_collection", return_value=(22, cutoff, stock_at, None)),
            patch("utils.live_refresh.supplement_stock_history", side_effect=lambda _url, _stock, archive, *_: (archive, [])),
            patch("utils.live_dashboard_data.read_dashboard_window", return_value=self.live),
            patch("utils.live_dashboard_data.read_dashboard_weather", return_value=
                  live_analysis.read_dashboard_weather("FIXTURE", self.day, cutoff)),
            patch("utils.weather_demand_predictor.run_weather_candidate_prediction", side_effect=predict) as model,
        ):
            self.assertEqual(live_refresh.refresh_once(cutoff + timedelta(minutes=1))["status"], "published")
            self.assertEqual(live_refresh.refresh_once(cutoff + timedelta(minutes=2))["status"], "up_to_date")
        model.assert_called_once()
        self.reader.side_effect = OSError("The live views should use the published inputs")
        app = AppTest.from_file(APP, default_timeout=10).run()
        for page in ("live_dashboard", "live_details", "live_promotion", "live_relocation"):
            app.switch_page(f"pages/{page}.py").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.selectbox(key=f"{page}_basis_hour").options[0], "09:00")
        self.reader.assert_not_called()

    def test_legacy_cached_analysis_renders_and_can_refresh_coverage(self):
        legacy = live_analysis.load_live_analysis(datetime.now(KST))
        object.__delattr__(legacy, "source_slots")
        with patch.object(live_analysis, "load_live_analysis", side_effect=[legacy, OSError("Neon unavailable")]):
            app = AppTest.from_file(APP, default_timeout=10).run()
            self.assertFalse(app.exception)
            app.button(key="refresh_live_analysis").click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("마지막 정상 분석" in item.value for item in app.warning))
            self.assertFalse(any("이용 실적 수집 지연" in item.value for item in app.warning))
            self.assertTrue(any("공급 부족 정류소" in item.value for item in app.markdown))

            app.switch_page("pages/settings.py").run()
            self.assertFalse(app.exception)
            self.assertTrue(any("이용 이력 수집 범위 미확인" in item.value for item in app.caption))

        stock = self.live["stock"]
        latest = stock.loc[stock["observed_at"].eq(stock["observed_at"].max())].copy()
        latest["observed_at"] += pd.Timedelta(minutes=5)
        self.live["stock"] = pd.concat([stock, latest], ignore_index=True)
        with patch("utils.live_views.datetime") as clock:
            clock.now.return_value = latest["observed_at"].max() + timedelta(minutes=5)
            app.switch_page("pages/live_dashboard.py").run()
            app.button(key="refresh_live_analysis").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(any("이용 실적 수집 지연" in item.value for item in app.warning))

    def test_detail_refresh_rereads_stock_without_collecting(self):
        with patch("utils.live_operations.collect_and_save_stock") as collect, patch("utils.live_views.datetime") as clock:
            clock.now.return_value = self.live["stock"]["observed_at"].max() + timedelta(minutes=10)
            app = AppTest.from_file(APP, default_timeout=10).run().switch_page("pages/live_details.py").run()
            initial = app.button(key="refresh_live_analysis").proto.help
            app.button(key="refresh_live_analysis").click().run()
            self.assertFalse(app.exception)
            same = app.button(key="refresh_live_analysis").proto.help
            self.assertEqual(same, initial)
            stock = self.live["stock"]
            latest = stock.loc[stock["observed_at"].eq(stock["observed_at"].max())].copy()
            latest["observed_at"] += pd.Timedelta(minutes=5)
            self.live["stock"] = pd.concat([stock, latest], ignore_index=True)
            app.button(key="refresh_live_analysis").click().run()
            self.assertFalse(app.exception)
            new = app.button(key="refresh_live_analysis").proto.help
            self.assertIn("09:35:00 KST", new)
            self.assertEqual(self.reader.call_count, 3)
            collect.assert_not_called()

    def test_kakao_locations_render_without_neon_analysis(self):
        self.reader.side_effect = OSError("Neon unavailable")
        with patch("utils.live_views.get_kakao_map_js_key", return_value="fixture-map"), patch(
            "utils.live_views.render_kakao_station_map", return_value=None,
        ) as render_map:
            app = AppTest.from_file(APP, default_timeout=10).run()
        self.assertFalse(app.exception)
        self.assertTrue(any(item.value == "정류소 현황 지도" for item in app.subheader))
        render_map.assert_called_once()
        markers = render_map.call_args.kwargs["marker_data"]
        self.assertEqual(len(markers), 3)
        self.assertTrue(all(marker["stock"] is None for marker in markers))

    def test_dashboard_map_selection_displays_actual_stock_and_station_details(self):
        with patch("utils.live_views.get_kakao_map_js_key", return_value="fixture-map"), patch(
            "utils.live_views.render_kakao_station_map", return_value="ST-A",
        ) as render_map:
            app = AppTest.from_file(APP, default_timeout=10).run()
            self.assertFalse(app.exception)
            metrics = {item.label: item.value for item in app.metric}
            self.assertEqual(metrics["최신 관측 재고"], "30대")
            self.assertEqual(metrics["예상 종료 재고"], "28대")
            self.assertTrue(any(item.value == "선택 정류소 상세" for item in app.subheader))
            self.assertFalse(any("이용 실적 수집 지연" in item.value for item in app.warning))
            markers = {row["id"]: row for row in render_map.call_args.kwargs["marker_data"]}
            self.assertEqual(markers["ST-A"]["stock"], 30)
            self.assertEqual(markers["ST-B"]["stock"], 0)
            self.assertIsNone(markers["ST-1069"]["stock"])

            render_map.return_value = None
            app.button(key="live_dashboard_back_to_priority").click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any(item.value == "우선 확인 정류소" for item in app.subheader))
            self.assertIsNone(render_map.call_args.kwargs["selected_station_id"])


class SharedAnalysisTests(unittest.TestCase):
    def test_last_successful_value_survives_incomplete_refresh(self):
        from types import SimpleNamespace

        good = SimpleNamespace(issue=None, notes=())
        partial = SimpleNamespace(issue="예측 파일 없음", notes=())
        now = datetime.now(KST)
        store = live_analysis.LiveAnalysisStore()
        with patch.object(live_analysis, "load_live_analysis", side_effect=[good, partial]) as load:
            self.assertIs(store.get(now).analysis, good)
            self.assertIs(store.get(now).analysis, good)
            view = store.get(now, force=True)
            self.assertIs(view.analysis, good)
            self.assertEqual(view.message, partial.issue)
            self.assertEqual(load.call_count, 2)

    def test_elapsed_hour_holds_the_complete_analysis_until_new_inputs_are_connected(self):
        from types import SimpleNamespace

        observed = datetime(2026, 12, 22, 23, 20, tzinfo=KST)
        reference = pd.Timestamp(observed).floor("h")
        prior = SimpleNamespace(issue=None, notes=(), observed_at=observed, reference_at=reference, responses={"old": True})
        recomputed = SimpleNamespace(issue=None, notes=(), observed_at=observed, reference_at=reference, responses={"new": False})
        new_observed = observed + timedelta(hours=1)
        pending = SimpleNamespace(issue="연속 예측 대기", notes=(), observed_at=new_observed)
        valid = SimpleNamespace(issue=None, notes=(), observed_at=new_observed,
                                reference_at=pd.Timestamp(new_observed).floor("h"), responses={"new": True})
        store = live_analysis.LiveAnalysisStore()
        with patch.object(live_analysis, "load_live_analysis", side_effect=[prior, recomputed, pending, valid]):
            self.assertIs(store.get(observed).analysis, prior)
            waiting = store.get(reference + timedelta(hours=1))
            self.assertIs(waiting.analysis, prior)
            self.assertEqual(waiting.message, live_analysis.WAITING_FOR_STOCK)
            self.assertIs(store.get(new_observed, force=True).analysis, prior)
            self.assertIs(store.get(new_observed, force=True).analysis, valid)


class DashboardChartTests(unittest.TestCase):
    def test_daily_chart_keeps_three_series_and_preserves_missing_values(self):
        from types import SimpleNamespace

        day = pd.Timestamp("2026-12-21")
        events = pd.DataFrame({"hour": [0, 1, 2], "station_id": ["A"] * 3, "rent": [0, 2, 7], "return": [3, 1, 5]})
        fields = ["대여소_ID", "기준_시간대", "대여예측건수", "반납예측건수"]
        baseline = pd.DataFrame([("A", h, 5, 6) for h in range(24)], columns=fields)
        updated = pd.DataFrame([("A", 1, 8, 9), ("A", 2, 3, 4)], columns=fields)
        analysis = SimpleNamespace(
            events=events, day=day, prediction=updated, reference_at=day + pd.Timedelta(hours=2),
            source_slots=pd.DataFrame({"hour": [0, 2], "status": ["success", "success"]}),
        )

        usage, standard = daily_demand_chart_data(analysis, updated, baseline)

        self.assertEqual(usage.loc[0, "rent"], 0)
        self.assertTrue(usage["rent"].iloc[1:].isna().all())
        self.assertEqual(usage.loc[2, "대여예측건수"], 3)
        self.assertTrue(pd.isna(usage.loc[1, "대여예측건수"]))
        self.assertEqual(standard["대여예측건수"].tolist(), [5] * 24)
        figure = usage_figure(usage, standard, day, kind="대여")
        traces = {trace.name: trace for trace in figure.data}
        self.assertEqual(traces["일일 기준 예측 대여"].line.dash, "dot")
        self.assertEqual(traces["갱신 예측 대여"].line.dash, "solid")
        self.assertEqual(figure.layout.xaxis.hoverformat, "%H:%M")

    def test_weather_context_drops_late_rows_and_keeps_unknown_distinct_from_zero(self):
        from types import SimpleNamespace

        day = pd.Timestamp("2026-12-21")
        hours = pd.date_range(day, periods=24, freq="h", tz=KST)
        observations = pd.DataFrame({
            "observed_at": [hours[8], hours[9]], "received_at": [hours[8], hours[10]],
            "rain_start_at": [hours[7], hours[8]], "강수량": [0., 3.], "풍속": [None, 2.],
        })
        forecasts = pd.DataFrame({
            "target_at": [hours[10], hours[11]], "as_of": [hours[9], hours[10]],
            "weather_received_at": [hours[9], hours[10]], "기온": [4., 5.],
        })
        data = SimpleNamespace(day=day, reference_at=hours[9], prepared_at=hours[9], publication=None,
                               observed_weather=observations, forecast_weather=forecasts)

        context = live_weather_context(data)
        observed, = context["시간대별 실측"]
        forecast, = context["수요 예측에 저장된 기상 예보"]
        self.assertEqual(observed["시각(KST)"], "08:00")
        self.assertEqual(observed["강수량(mm)"], 0)
        self.assertIsNone(observed["풍속(m/s)"])
        self.assertEqual(forecast["시각(KST)"], "10:00")

    def test_carryover_return_does_not_fill_missing_source_hours(self):
        from types import SimpleNamespace

        day = pd.Timestamp("2026-12-21")
        events = pd.DataFrame({"hour": [0], "rent": [float("nan")], "return": [19]})
        prediction = pd.DataFrame({"기준_시간대": [18], "대여예측건수": [2.], "반납예측건수": [3.]})
        usage = hourly_usage(events, prediction, day)
        chart = usage_figure(usage, usage, day)
        self.assertNotIn("실제 대여", [trace.name for trace in chart.data])
        returns = next(trace for trace in chart.data if trace.name == "실제 반납")
        self.assertEqual(returns.y[0], 19)
        self.assertTrue(pd.isna(returns.y[1:]).all())
        analysis = SimpleNamespace(day=day, source_slots=pd.DataFrame({"hour": []}))
        self.assertEqual(usage_slot_counts(analysis, datetime(2026, 12, 21, 2, 29, tzinfo=KST)), (0, 0, 0))
        self.assertEqual(usage_slot_counts(analysis, datetime(2026, 12, 21, 2, 30, tzinfo=KST)), (0, 1, 1))

    def test_combines_weather_and_usage_without_filling_missing_hours(self):
        day = pd.Timestamp("2026-12-21")
        hours = pd.date_range(day, periods=4, freq="h", tz="Asia/Seoul")
        events = pd.DataFrame({"hour": [0, 2], "rent": [0, 2], "return": [3, 1]})
        forecast = pd.DataFrame({"기준_시간대": [2, 3], "대여예측건수": [2., 4.], "반납예측건수": [3., 5.]})
        actual_weather = pd.DataFrame({"observed_at": hours[[1, 3]], "rain_start_at": hours[[0, 2]],
                                       "기온": [4., 6.], "강수량": [0., 1.5]})
        forecast_weather = pd.DataFrame({"target_at": hours[[2, 3]], "기온": [6., 7.], "강수량": [0., 2.]})
        usage = hourly_usage(events, forecast, day)
        figure = usage_figure(usage, usage, day)
        weather = weather_figure(actual_weather, forecast_weather, day)
        traces = {trace.name: trace for trace in (*figure.data, *weather.data)}
        self.assertEqual(traces["실제 대여"].type, "bar")
        self.assertEqual(traces["일일 기준 예측 반납"].line.dash, "dot")
        self.assertEqual(traces["갱신 예측 반납"].line.dash, "solid")
        self.assertEqual(traces["실측 기온"].yaxis, "y")
        self.assertEqual(traces["예보 강수량"].type, "bar")
        self.assertEqual(traces["실측 강수량"].yaxis, "y2")
        self.assertEqual(figure.layout.legend.xanchor, "right")
        self.assertGreater(figure.layout.legend.y, 1)
        self.assertEqual(traces["실제 대여"].y[0], 0)
        self.assertTrue(pd.isna(traces["실제 대여"].y[1]))
        self.assertTrue(pd.isna(traces["실측 기온"].y[2]))
        self.assertFalse(traces["실측 기온"].connectgaps)
        self.assertEqual(traces["실측 강수량"].y[0], 0)
        self.assertTrue(pd.isna(traces["실측 강수량"].y[1]))
