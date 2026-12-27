import unittest
from unittest.mock import patch

import pandas as pd

from utils.live_dashboard_data import day_inventory
from utils.live_inventory import (
    PRIORITIES, bounds_from_history, classify_projection, forecast_inventory, forecast_operating_day, project_from_observed_stock,
    has_contiguous_stock_forecast, simulate_live_response,
)
from utils.promotion_simulator import load_current_promotion_settings


class LiveInventoryTests(unittest.TestCase):
    def test_projection_starts_at_observed_stock_and_excludes_unconfirmed_station(self):
        prediction = pd.DataFrame([
            {"대여소_ID": "ST-A", "기준_시간대": 9, "대여예측건수": 5, "반납예측건수": 1},
            {"대여소_ID": "ST-A", "기준_시간대": 10, "대여예측건수": 1, "반납예측건수": 3},
            {"대여소_ID": "ST-MISSING", "기준_시간대": 9, "대여예측건수": 1, "반납예측건수": 0},
        ])
        stock = pd.DataFrame([{"station_id": "ST-A", "bike_count": 3}])

        result = project_from_observed_stock(prediction, stock, reference_hour=9)

        self.assertEqual(result["대여소_ID"].unique().tolist(), ["ST-A"])
        self.assertEqual(result["관측시작재고"].tolist(), [3, 1])
        self.assertEqual(result["시작재고_구분"].tolist(), ["관측", "예측"])
        self.assertEqual(result["예상종료재고"].tolist(), [1, 3])
        self.assertEqual(result["예상수급잔액"].tolist(), [-1, 3])
        self.assertEqual(result["예상수급적자"].tolist(), [1, 0])
        self.assertEqual(result["예상_미충족대여수요"].tolist(), [2, 0])

    def test_partial_hour_and_gap_keep_projection_on_observed_timeline(self):
        prediction = pd.DataFrame([
            {"대여소_ID": "ST-A", "기준_시간대": hour, "대여예측건수": 2, "반납예측건수": 6}
            for hour in [8, 9, 11]
        ])
        stock = pd.DataFrame([{"station_id": "ST-A", "bike_count": 0}])
        result = forecast_inventory(prediction, stock, pd.Timestamp("2026-12-17 00:30", tz="UTC"))
        self.assertEqual(result["기준_시간대"].tolist(), [9])
        self.assertEqual(result["수요반영비율"].tolist(), [0.5])
        self.assertEqual(result[["대여예측건수", "반납예측건수"]].values.tolist(), [[1, 3]])
        self.assertEqual(result["관측시작재고"].tolist(), [0])
        self.assertEqual(result["예상종료재고"].tolist(), [3])
        self.assertEqual(result["예상수급적자"].tolist(), [0])
        self.assertEqual(result["예상_미충족대여수요"].tolist(), [1])

    def test_publication_requires_connected_hours_for_confirmed_stations_only(self):
        observed_at = pd.Timestamp("2026-12-17 23:37", tz="Asia/Seoul")
        stock = pd.DataFrame({"station_id": ["ST-A"], "bike_count": [0]})
        following_day = pd.DataFrame({"기준_날짜": ["2026-12-18"], "기준_시간대": [0], "대여소_ID": ["ST-A"]})
        self.assertFalse(has_contiguous_stock_forecast(following_day, stock, observed_at))
        current_day = following_day.assign(기준_날짜="2026-12-17", 기준_시간대=23)
        self.assertTrue(has_contiguous_stock_forecast(current_day, stock, observed_at))
        at_twenty = observed_at - pd.Timedelta(hours=3)
        gap = pd.concat([current_day.assign(기준_시간대=20), current_day.assign(기준_시간대=22)])
        self.assertFalse(has_contiguous_stock_forecast(gap, stock, at_twenty))
        contiguous = pd.concat([gap, current_day.assign(기준_시간대=21), current_day.assign(대여소_ID="ST-UNKNOWN")])
        self.assertTrue(has_contiguous_stock_forecast(contiguous, stock, at_twenty))

    def test_latest_snapshot_projects_only_confirmed_stations_for_remaining_21_hours(self):
        day = pd.Timestamp("2026-12-17")
        midnight = day.tz_localize("Asia/Seoul")
        updated_at = midnight + pd.Timedelta(hours=3, minutes=15)
        confirmed = [f"ST-{i}" for i in range(186)]
        missing = ["ST-1069", "ST-2555"]
        stock = pd.DataFrame(
            [(midnight, station, 20) for station in confirmed + missing]
            + [(updated_at, station, 18 if index < 48 else 17) for index, station in enumerate(confirmed)],
            columns=["observed_at", "station_id", "bike_count"],
        )
        prediction = pd.MultiIndex.from_product(
            [confirmed + missing, range(24)], names=["대여소_ID", "기준_시간대"],
        ).to_frame(index=False).assign(기준_날짜=day, 대여예측건수=4, 반납예측건수=0)
        file_history = pd.DataFrame(columns=["정류소_ID", "현재재고", "기준시각"])
        latest, observed_at, opening_stock, history = day_inventory(stock, day, file_history)
        bounds = prediction[["대여소_ID", "기준_시간대"]].assign(하한재고=5, 상한재고=15)
        projection, opening, _ = forecast_operating_day(
            prediction, latest, observed_at, opening_stock, history, bounds, day,
        )

        self.assertEqual(observed_at, updated_at)
        self.assertEqual(latest["bike_count"].sum(), 3210)
        self.assertEqual(len(projection), 3906)
        self.assertEqual(set(projection["대여소_ID"]), set(confirmed))
        self.assertEqual(set(opening["대여소_ID"]), set(confirmed + missing))
        self.assertFalse(projection.duplicated(["대여소_ID", "기준_시간대"]).any())
        self.assertFalse(projection.drop(columns=PRIORITIES).isna().any().any())
        first = projection[projection["기준_시간대"].eq(3)]
        self.assertTrue(first["대여예측건수"].eq(3).all())
        self.assertTrue(first["수요반영비율"].eq(0.75).all())
        self.assertTrue(projection.loc[projection["기준_시간대"].gt(3), "대여예측건수"].eq(4).all())
        self.assertTrue(projection["예상종료재고"].ge(0).all())

    def test_reuses_promotion_and_relocation_on_observed_inventory(self):
        prediction = pd.DataFrame([
            {"대여소_ID": station_id, "기준_시간대": 9, "대여예측건수": 6 if station_id == "ST-B" else 0, "반납예측건수": 0}
            for station_id in ["ST-A", "ST-B", "ST-1069", "ST-2555"]
        ])
        # Include two historical-stock rows to ensure the recommendation layer
        # still restricts itself to stations in the latest snapshot.
        stock = pd.DataFrame({
            "station_id": ["ST-A", "ST-B", "ST-1069", "ST-2555"], "bike_count": [30, 0, 60, 0],
        })
        confirmed = {"ST-A", "ST-B"}
        bounds = prediction[["대여소_ID", "기준_시간대"]].assign(하한재고=5, 상한재고=15)
        stations = pd.DataFrame({
            "대여소_ID": ["ST-A", "ST-B", "ST-1069", "ST-2555"],
            "대여소명": ["A", "B", "1069", "2555"],
            "위도": [37.55, 37.562, 37.551, 37.561], "경도": [126.8] * 4,
        })
        day = pd.Timestamp("2026-12-17")
        projection = classify_projection(forecast_inventory(prediction, stock, day.replace(hour=9)), bounds)
        self.assertEqual(projection.set_index("대여소_ID").at["ST-B", "예상수급적자"], 6)
        settings = load_current_promotion_settings()
        settings["participation_rates"][3] = 0.0
        with patch("utils.live_inventory.load_current_promotion_settings", return_value=settings):
            result = simulate_live_response(projection, stations, day, 3, 9, confirmed_station_ids=confirmed)
        self.assertEqual(set(result["relocation"]["공급정류소_ID"]), {"ST-A"})
        self.assertEqual(set(result["relocation"]["수요정류소_ID"]), {"ST-B"})
        self.assertEqual(result["baseline_shortage"], 5)
        self.assertEqual(result["after_promotion"], 5)
        self.assertEqual(result["after_relocation"], 0)
        self.assertEqual(result["relocation"]["이동수량"].tolist(), [5])

        settings["participation_rates"][3] = 1.0
        with patch("utils.live_inventory.load_current_promotion_settings", return_value=settings):
            result = simulate_live_response(projection, stations, day, 3, 9, confirmed_station_ids=confirmed)
        self.assertEqual(set(result["promotion"]["공급정류소"]), {"ST-A"})
        self.assertEqual(set(result["promotion"]["수요정류소"]), {"ST-B"})
        self.assertEqual(result["promotion"]["가상이동량"].tolist(), [5])
        self.assertEqual(result["after_promotion"], 0)
        self.assertTrue(result["relocation"].empty)

    def test_bounds_use_observations_before_the_selected_day(self):
        day = pd.Timestamp("2026-12-17")
        projection = pd.DataFrame({"대여소_ID": ["ST-A"], "기준_시간대": [9], "예상종료재고": [5]})
        history = pd.DataFrame({
            "정류소_ID": ["ST-A"] * 5,
            "기준시각": pd.to_datetime([
                "2026-12-09 09:15", "2026-12-10 09:15", "2026-12-10 09:45", "2026-12-17 09:00", "2026-12-18 09:00",
            ]),
            "현재재고": [50, 40, 8, 80, 100],
        })
        bounds = bounds_from_history(projection, history, day)
        result = classify_projection(projection, bounds).iloc[0]
        self.assertEqual((result["하한재고"], result["상한재고"], result["운영상태"]), (8, 18, "공급부족"))

    def test_live_rounding_and_priorities_match_the_existing_policy(self):
        stations = ["A", "B", "C", "D", "E", "UNKNOWN"]
        prediction = pd.DataFrame({
            "대여소_ID": stations, "기준_시간대": [9] * 6, "대여예측건수": [1., 1., 0., 0., 0., 100.],
            "반납예측건수": [1., 1., 0., 0., 0., 0.],
        })
        stock = pd.DataFrame({"station_id": stations[:-1], "bike_count": [0, 1, 3, 20, 32]})
        bounds = prediction[["대여소_ID", "기준_시간대"]].assign(하한재고=5, 상한재고=15)
        result = project_from_observed_stock(prediction, stock, 9, bounds, remaining_fraction=0.5).set_index("대여소_ID")
        self.assertEqual(result.loc["A", ["대여수요_정수", "반납량_정수", "예상_미충족대여수요", "예상종료재고"]].tolist(), [1, 1, 1, 1])
        self.assertEqual(result.loc[["A", "B", "C"], "부족우선순위"].tolist(), [1., 1., 2.])
        self.assertEqual(result.loc[["D", "E"], "초과우선순위"].tolist(), [2., 1.])
        self.assertNotIn("UNKNOWN", result.index)
        small = prediction.loc[prediction["대여소_ID"].eq("A")].assign(대여예측건수=3.)
        at = pd.Timestamp("2026-12-17 09:50")
        self.assertEqual(forecast_inventory(small, stock, at).iloc[0]["대여수요_정수"], 1)


if __name__ == "__main__":
    unittest.main()
