"""Exercise the deployed entrypoint with external services and model loading blocked."""
from contextlib import ExitStack
from io import BytesIO
import json
from datetime import date, datetime, timezone
from pathlib import Path
import socket
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]


class PublicSnapshotTest(unittest.TestCase):
    def test_public_feed_retains_the_last_success_on_error_or_regression(self):
        from utils.public_feed import PublicFeed
        from utils.public_snapshot import BUNDLE

        fallback = BUNDLE.read_bytes()
        newer = BytesIO()
        with ZipFile(BytesIO(fallback)) as original, ZipFile(newer, "w") as updated:
            for name in original.namelist():
                data = original.read(name)
                if name == "manifest.json":
                    manifest = json.loads(data)
                    manifest["prepared_at"] = "2026-12-28T15:39:00+09:00"
                    data = json.dumps(manifest).encode()
                updated.writestr(name, data)

        def response(bundle):
            result = Mock(status_code=200, headers={})
            result.iter_content.return_value = [bundle]
            return result

        feed = PublicFeed(fallback)
        with patch("utils.public_feed.monotonic", side_effect=[1, 65, 129]), patch(
            "utils.public_feed.requests.get",
        ) as get:
            get.return_value.__enter__.side_effect = [response(newer.getvalue()), response(fallback), OSError()]
            accepted, regressed, unavailable = feed.get(), feed.get(), feed.get()
        self.assertFalse(accepted.error)
        self.assertTrue(regressed.error)
        self.assertTrue(unavailable.error)
        self.assertEqual(accepted.bundle, newer.getvalue())
        self.assertEqual(regressed.bundle, accepted.bundle)
        self.assertEqual(unavailable.bundle, accepted.bundle)

    def test_shared_pages_without_services(self):
        connect = socket.socket.connect
        calls = []

        def block(*args, **kwargs):
            calls.append("external service or model load")
            raise AssertionError(calls[-1])

        def local_only(sock, address):
            if isinstance(address, tuple) and address[0] not in (
                "localhost",
                "127.0.0.1",
                "::1",
            ):
                block()
            return connect(sock, address)

        from utils.public_feed import FeedView, bundle_time
        from utils.public_snapshot import BUNDLE

        data = BUNDLE.read_bytes()
        offline_view = FeedView(data, bundle_time(data), datetime.now(timezone.utc), False)
        with ExitStack() as stack:
            stack.enter_context(patch("utils.public_feed.PublicFeed.get", return_value=offline_view))
            stack.enter_context(patch.object(socket.socket, "connect", local_only))
            for target in (
                "psycopg.connect",
                "joblib.load",
                "requests.sessions.Session.request",
                "utils.live_analysis.load_live_analysis",
                "utils.operations_assistant._stream_nvidia",
                "utils.relocation_route_ui.build_vehicle_routes",
                "utils.live_views._stored_chart_weather",
                "utils.live_dashboard_data.read_dashboard_window",
                "utils.live_views.load_current_aws_weather",
            ):
                stack.enter_context(patch(target, side_effect=block))
            app = AppTest.from_file(
                str(ROOT / "public_demo/app.py"), default_timeout=20
            ).run()

            def check():
                self.assertFalse(app.exception, [e.message for e in app.exception])
                self.assertFalse(app.error, [e.value for e in app.error])

            def page(name):
                app.switch_page(f"pages/{name}.py").run()
                check()

            check()
            self.assertEqual(
                len([node for node in app.sidebar if node.type == "page_link"]), 7
            )
            self.assertTrue(any("공개 데모" in node.value for node in app.sidebar.caption))
            charts = {node.proto.id.split("-")[-1]: node.proto for node in app.get("plotly_chart")}
            self.assertTrue({"live_demand_rent", "live_demand_return", "live_weather", "live_weather_humidity_wind"} <= charts.keys())
            self.assertEqual({row["name"] for row in json.loads(charts["live_weather"].spec)["data"]}, {"실측 기온", "실측 강수량"})
            self.assertTrue(all("적정 재고" in row["hovertemplate"] for row in json.loads(charts["live_dashboard_map_0"].spec)["data"]))
            second_weather = json.loads(charts["live_weather_humidity_wind"].spec)
            self.assertEqual([(row["name"], row["type"]) for row in second_weather["data"]],
                             [("실측 습도", "scatter"), ("실측 풍속", "bar")])
            self.assertFalse(json.loads(charts["live_demand_rent"].config)["displayModeBar"])
            self.assertTrue(app.button(key="refresh_live_analysis").disabled)
            self.assertIn("재고 수집", app.button(key="refresh_live_analysis").proto.help)
            app.selectbox(key="live_dashboard_basis_day").set_value(date(2026, 12, 27)).run()
            check()
            page("live_details")
            status = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_overall_status"))
            status_chart = json.loads(status.proto.spec)
            self.assertFalse(status_chart["layout"]["showlegend"])
            self.assertEqual(status_chart["layout"]["margin"]["t"], 12)
            heading = next(item.value for item in app.markdown if 'aria-label="운영 상태 범례"' in item.value)
            ordered_labels = [f"{group} {state}" for group in ("예측", "실제")
                              for state in ("공급부족", "적정", "공급과잉")]
            self.assertEqual(sorted(ordered_labels, key=heading.index), ordered_labels)
            usage_chart = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_overall_usage"))
            rentals, _, returns, *_ = json.loads(usage_chart.proto.spec)["data"]
            self.assertEqual(returns["name"], "실제 반납량")
            self.assertLess(rentals["legendrank"], returns["legendrank"])
            self.assertLess(returns["legendrank"], json.loads(usage_chart.proto.spec)["data"][1]["legendrank"])
            self.assertTrue(returns["showlegend"])
            self.assertEqual(returns["marker"]["color"], "#2563EB")
            for key, bar in (("live_demand_rent", rentals), ("live_demand_return", returns)):
                trace = next(trace for trace in json.loads(charts[key].spec)["data"] if trace["type"] == "bar")
                self.assertEqual(trace["marker"], bar["marker"])
            self.assertEqual(app.selectbox(key="live_details_basis_day").value, date(2026, 12, 27))
            selector = app.selectbox(key="live_detail_station")
            selector.select_index(1).run()
            check()
            page("live_history")
            app.selectbox(key="history_primary_day").set_value(date(2026, 12, 22)).run()
            app.selectbox(key="history_compare_day").set_value(date(2026, 12, 27)).run()
            app.selectbox(key="history_primary_hour").select_index(0).run()
            check()
            self.assertTrue(app.dataframe)
            for label, color in zip(("실제 대여량 차이", "실제 반납량 차이", "공급 부족 정류소 수 차이", "공급 과잉 정류소 수 차이"),
                                    ("#E45756", "#447DB8", "#E3A23B", "#8B6BCB"), strict=True):
                self.assertTrue(any(label in node.value and f"border-top: 4px solid {color}" in node.value
                                    for node in app.markdown))
            for node in app.get("plotly_chart"):
                chart = json.loads(node.proto.spec)
                self.assertEqual(chart["layout"]["xaxis"]["hoverformat"], "%H:%M")
                self.assertEqual([row["name"].split()[0] for row in chart["data"]], ["조회일", "비교일"])
            page("live_promotion")
            promotion_chart = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_promotion_stages"))
            series = json.loads(promotion_chart.proto.spec)["data"]
            self.assertEqual(series[0]["textposition"], "inside")
            self.assertEqual(series[1]["line"]["color"], "#C13838")
            self.assertEqual(series[0]["hovertemplate"], "기대 이동량: %{y:,.1f}대<extra></extra>")
            effect = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_promotion_effect"))
            reductions = json.loads(effect.proto.spec)
            self.assertEqual(reductions["layout"]["hovermode"], "closest")
            self.assertTrue(any("outside" in trace["textposition"] for trace in reductions["data"]))
            for trace in reductions["data"]:
                self.assertEqual(trace["hovertemplate"], f"{trace['name']}: %{{y:.2f}}%<extra></extra>")
            connections = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_promotion_connections"))
            self.assertEqual(json.loads(connections.proto.spec)["data"][0]["texttemplate"], "%{y:.2f}대")
            app.radio(key="live_promotion_stage_widget").set_value(2).run()
            app.button(key="confirm_promotion").click().run()
            app.button(key="apply_promotion").click().run()
            check()
            self.assertEqual(app.session_state["live_policy_stage"], 2)
            page("live_relocation")
            app.radio(key="live_vehicle_selector").set_value(2).run()
            app.button(key="live_apply_assignments").click().run()
            check()
            self.assertTrue(app.button(key="live_route_request").disabled)
            self.assertTrue(app.get("download_button"))
            page("ai_report")
            self.assertTrue(app.get("image"))
            self.assertTrue(app.button(key="generate_live_report").disabled)
            self.assertEqual(app.selectbox(key="ai_report_rolling_reference_hour").value, 15)
            self.assertEqual(app.selectbox(key="ai_report_stage_select").value, 2)
            app.button(key="open_operations_assistant_live_report").click().run()
            check()
            self.assertEqual(app.button(key="assistant_close").label, "×")
            self.assertFalse(any(button.label == "최소화" for button in app.button))
            app.button(key="assistant_close").click().run()
            page("settings")
            self.assertTrue(any("수요 예측 모델 성능" == e.label for e in app.expander))
            self.assertTrue(all(b.disabled for b in app.button if not (b.key or "").startswith("open_operations_assistant")))
            self.assertEqual(calls, [])
