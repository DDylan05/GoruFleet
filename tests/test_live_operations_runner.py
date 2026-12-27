import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from utils import live_operations_runner as runner
from utils.promotion_simulator import load_current_promotion_settings


class LiveOperationsRunnerTests(unittest.TestCase):
    def test_candidate_generation_to_relocation_uses_latest_and_seven_day_history(self):
        day = pd.Timestamp.now(tz="Asia/Seoul").normalize()
        # Freeze the operating clock in this fixture so midnight and any time of day work.
        observed_at = day + pd.Timedelta(hours=9, minutes=30)
        stations = pd.DataFrame({
            "대여소_ID": ["ST-A", "ST-B", "ST-1069"], "대여소명": ["A", "B", "1069"],
            "위도": [37.55, 37.562, 37.551], "경도": [126.8] * 3,
        })
        stock = pd.DataFrame([
            (observed_at - pd.Timedelta(days=7), "ST-A", 5),
            (observed_at - pd.Timedelta(days=7), "ST-B", 5),
            (observed_at - pd.Timedelta(minutes=10), "ST-1069", 100),
            (observed_at, "ST-A", 30), (observed_at, "ST-B", 0),
        ], columns=["observed_at", "station_id", "bike_count"])
        settings = load_current_promotion_settings()
        settings["participation_rates"][3] = 0.0

        with TemporaryDirectory() as temporary:
            path = Path(temporary)
            prediction_path = path / f"demand_forecast_{day:%Y%m%d}.csv"
            daily = pd.DataFrame({
                "기준_날짜": [day.date()] * 3, "대여소_ID": stations["대여소_ID"], "기준_시간대": [9] * 3,
                "대여예측건수": [0., 1., 0.], "반납예측건수": [0., 1., 0.],
            })
            daily.to_csv(prediction_path, index=False)
            daily.assign(하한재고=0, 상한재고=99).to_csv(path / f"operations_result_{day:%Y%m%d}.csv", index=False)

            def predict_into_staging(_day, *, output_dir, database_url):
                staged = Path(output_dir) / prediction_path.name
                staged.write_bytes(prediction_path.read_bytes())
                return SimpleNamespace(forecast_path=staged, as_of=observed_at)

            with (
                patch.object(runner, "datetime") as clock,
                patch.object(runner, "load_neon_database_url", return_value="TEST"),
                patch.object(runner, "WEATHER_PREDICTION_DIR", path / "published"),
                patch.object(runner, "_last_live_runs", {}),
                patch("utils.live_refresh.read_publication", return_value=None),
                patch.object(runner, "read_dashboard_window", return_value={"stock": stock}),
                patch.object(runner, "load_station_master", return_value=stations),
                patch("utils.operations_simulator.OPERATIONS_DIR", path),
                patch("utils.live_inventory.load_current_promotion_settings", return_value=settings),
                patch("utils.weather_demand_predictor.run_weather_candidate_prediction",
                      side_effect=predict_into_staging) as predict,
            ):
                clock.now.return_value = observed_at
                run = runner.run_candidate_live_operations(backfill_stock_history=False)
                clock.now.return_value = observed_at.ceil("h")
                held = runner.run_candidate_live_operations(backfill_stock_history=False)

        predict.assert_called_once()
        self.assertEqual(predict.call_args.args, (day.date().isoformat(),))
        self.assertEqual(predict.call_args.kwargs["database_url"], "TEST")
        self.assertEqual(held.observed_at, observed_at)
        self.assertIs(held.projection, run.projection)
        self.assertIs(held.response, run.response)
        self.assertIn("새 시간대의 재고 수집", held.messages[-1])
        self.assertEqual(run.observed_at, observed_at)
        self.assertEqual(run.unconfirmed_station_ids, ("ST-1069",))
        self.assertEqual(run.response_hour, 9)
        rows = run.projection.set_index("대여소_ID")
        self.assertEqual(rows.at["ST-B", "대여수요_정수"], 1)
        self.assertEqual(rows.at["ST-B", "예상_미충족대여수요"], 1)
        self.assertEqual(rows.at["ST-B", "하한재고"], 5)
        self.assertEqual(run.response["baseline_shortage"], 4)
        self.assertEqual(run.response["after_relocation"], 0)
        self.assertEqual(run.response["relocation"]["수요정류소_ID"].tolist(), ["ST-B"])
