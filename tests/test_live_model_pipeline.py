import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from utils import daily_model_pipeline as daily
from utils.demand_predictor import run_demand_prediction
from utils.live_model_pipeline import run_live_model_update
from utils.live_training_data import TrainingBuildReport


class LiveModelPipelineTests(unittest.TestCase):
    def setUp(self):
        dates = pd.date_range("2026-12-01", periods=16)
        self.panel = pd.MultiIndex.from_product(
            [dates, range(24), ["ST-A", "ST-B"]],
            names=["기준_날짜", "기준_시간대", "정류소_ID"],
        ).to_frame(index=False)
        self.panel["대여"] = self.panel["기준_시간대"] % 5
        self.panel["반납"] = self.panel["기준_시간대"] % 7
        self.report = TrainingBuildReport(
            requested_start=dates[0].date(),
            requested_end=dates[-1].date(),
            included_dates=tuple(dates.date),
            incomplete_dates=(),
            unverified_station_ids=(),
            row_count=len(self.panel),
            rent_total=int(self.panel["대여"].sum()),
            return_total=int(self.panel["반납"].sum()),
            return_lookback_days=2,
        )

    def test_incomplete_panel_or_collection_cannot_start_model_training(self):
        with patch.object(daily, "evaluate_model") as evaluate:
            with self.assertRaisesRegex(ValueError, "완결성"):
                run_live_model_update(
                    self.panel,
                    replace(self.report, incomplete_dates=(self.report.requested_start,)),
                )
            with self.assertRaisesRegex(ValueError, "조합"):
                run_live_model_update(self.panel.iloc[1:], self.report)
        evaluate.assert_not_called()

    def test_models_round_trip_into_dashboard_forecast_and_preserve_legacy_pointer(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            legacy_pointer = root / "models" / "latest.json"
            legacy_pointer.parent.mkdir()
            legacy_pointer.write_text('{"model_date": "20261107"}', encoding="utf-8")
            prediction_dir = root / "outputs" / "prediction_results"
            with (
                patch.object(daily, "BASE_DIR", root),
                patch.object(daily, "MODEL_DIR", legacy_pointer.parent),
                patch.dict(daily.RF_PARAMS, {"n_estimators": 2, "n_jobs": 1}),
                patch("utils.demand_predictor.OUTPUT_DIR", prediction_dir),
            ):
                metadata = run_live_model_update(self.panel, self.report)
                forecast = run_demand_prediction(model_generation="2.0")
                # A failed new training run must keep the previously published version.
                with patch.object(daily, "fit_final_model", side_effect=RuntimeError("fit failed")):
                    with self.assertRaisesRegex(RuntimeError, "fit failed"):
                        run_live_model_update(self.panel, self.report)
                _, _, active = daily.load_latest_models(model_generation="2.0")

            self.assertEqual(active["model_version"], metadata["model_version"])
            self.assertEqual(metadata["collection_start"], "2026-11-29")
            self.assertEqual(metadata["collection_end"], "2026-12-16")
            self.assertEqual(metadata["evaluation_training_end"], "2026-12-02")
            self.assertEqual(metadata["validation_start"], "2026-12-03")
            self.assertEqual(metadata["validation_end"], "2026-12-16")
            self.assertEqual(metadata["station_count"], 2)
            for model in ["rental", "return"]:
                metrics = metadata[f"{model}_metrics"]
                self.assertEqual(metrics["train_rows"], 2 * 24 * 2)
                self.assertEqual(metrics["validation_rows"], 14 * 24 * 2)
                self.assertEqual(metrics["final_training_rows"], len(self.panel))
                self.assertTrue(all(key in metrics for key in ["MAE", "RMSE", "R2"]))
            self.assertEqual(len(forecast), 48)
            csv = pd.read_csv(prediction_dir / "demand_forecast_20261217.csv")
            self.assertTrue({
                "기준_날짜", "기준_시간대", "대여소_ID", "대여예측건수", "반납예측건수",
            }.issubset(csv.columns))
            self.assertEqual(legacy_pointer.read_text(encoding="utf-8"), '{"model_date": "20261107"}')
