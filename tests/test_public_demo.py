"""Exercise the deployed entrypoint with external services and model loading blocked."""
from contextlib import ExitStack
import json
from datetime import date
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]


class PublicSnapshotTest(unittest.TestCase):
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

        with ExitStack() as stack:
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
            self.assertTrue({"live_demand_rent", "live_demand_return", "live_weather"} <= charts.keys())
            self.assertEqual({row["name"] for row in json.loads(charts["live_weather"].spec)["data"]}, {"실측 기온", "실측 강수량"})
            self.assertTrue(all("적정 재고" in row["hovertemplate"] for row in json.loads(charts["live_dashboard_map_0"].spec)["data"]))
            self.assertFalse(json.loads(charts["live_demand_rent"].config)["displayModeBar"])
            app.selectbox(key="live_dashboard_basis_day").set_value(date(2026, 12, 27)).run()
            check()
            page("live_details")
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
            for node in app.get("plotly_chart"):
                chart = json.loads(node.proto.spec)
                self.assertEqual(chart["layout"]["xaxis"]["hoverformat"], "%H:%M")
                self.assertEqual([row["name"].split()[0] for row in chart["data"]], ["조회일", "비교일"])
            page("live_promotion")
            promotion_chart = next(node for node in app.get("plotly_chart") if node.proto.id.endswith("live_promotion_stages"))
            series = json.loads(promotion_chart.proto.spec)["data"]
            self.assertEqual(series[0]["textposition"], "inside")
            self.assertEqual(series[1]["line"]["color"], "#C13838")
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
            app.button(key="open_operations_assistant_live_report").click().run()
            check()
            self.assertTrue(any(button.label == "닫기" for button in app.button))
            self.assertFalse(any(button.label == "최소화" for button in app.button))
            app.button(key="assistant_close").click().run()
            page("settings")
            self.assertTrue(any("수요 예측 모델 성능" == e.label for e in app.expander))
            self.assertTrue(all(b.disabled for b in app.button if not (b.key or "").startswith("open_operations_assistant")))
            self.assertEqual(calls, [])
