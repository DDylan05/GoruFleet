import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import pandas as pd

from utils import daily_model_pipeline as daily
from utils import weather_demand_experiment as experiment
from utils import weather_model_training as training


class WeatherModelTrainingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.inputs = [self.root / f"{name}.csv" for name in ("demand", "weather", "stations", "metrics")]
        hours = pd.date_range("2026-09-19", periods=3 * 24, freq="h")
        stations = ["ST-A", "ST-B"]
        self.demand = pd.MultiIndex.from_product(
            [hours, stations], names=["hour", "정류소_ID"],
        ).to_frame(index=False)
        self.demand["기준_날짜"] = self.demand["hour"].dt.normalize()
        self.demand["기준_시간대"] = self.demand["hour"].dt.hour
        self.demand["대여"] = np.arange(len(self.demand)) % 11
        self.demand["반납"] = np.arange(len(self.demand)) % 7
        self.weather = pd.DataFrame({
            "기준_날짜": hours.normalize(), "기준_시간대": hours.hour,
            "기온": 10, "강수량": 0, "풍속": 2, "습도": 50,
        })
        metrics = pd.DataFrame([
            [target, model, experiment.EXPERIMENT_MODE, "과거 실측", 1.25, 2.5, 0.56, -0.125, 96, 48]
            for target in training.MODEL_NAMES for model in (experiment.WEATHER_LAGS, experiment.BASELINE)
        ], columns=training.EVALUATION_COLS)
        for path, frame in zip(self.inputs, [self.demand, self.weather, pd.DataFrame({"station_id": stations}), metrics]):
            frame.to_csv(path, index=False, encoding="utf-8-sig")
        self.enterContext(patch.object(training, "CANDIDATE_DIR", self.root / "candidates"))
        self.enterContext(patch.dict(daily.RF_PARAMS, {"n_estimators": 3, "n_jobs": 1}))
        self.stdout = io.StringIO()
        self.enterContext(redirect_stdout(self.stdout))
        self.options = {
            "version": "test-candidate", "validation_start": "2026-09-21", "data_end": "2026-09-21",
            "expected_station_count": 2, "batch_size": 2, "shutdown_after_success": os.name == "nt",
        }
        self.run_dir = self.root / "candidates" / self.options["version"]

    def test_batches_preserve_forest_and_predictions(self):
        panel = experiment.prepare_weather_experiment(
            self.demand, self.weather, station_ids={"ST-A", "ST-B"}, rainfall_interval="already_aligned",
            validation_end="2026-09-21", include_moving_average=False,
        )
        features = experiment.prepare_rf_features(panel, "대여", experiment.WEATHER_LAG_FEATURES)
        original = experiment.make_experiment_forest("대여", experiment.WEATHER_LAG_FEATURES)
        original.fit(features, panel["대여"])
        fitted = training._fit_model(features, panel["대여"], 2, "대여")
        self.assertEqual(
            [tree.random_state for tree in fitted.named_steps["model"].estimators_],
            [tree.random_state for tree in original.named_steps["model"].estimators_],
        )
        np.testing.assert_array_equal(fitted.predict(features), original.predict(features))
        self.assertIn("2/3 (66.7%)", self.stdout.getvalue())
        self.assertIn("예상 잔여", self.stdout.getvalue())

    def test_resume_saves_each_model_and_shuts_down_only_after_verification(self):
        original = training._fit_model

        def interrupt_second(features, target, batch_size, label):
            if label == "반납":
                raise KeyboardInterrupt
            return original(features, target, batch_size, label)

        with patch.object(training.subprocess, "run") as shutdown:
            with patch.object(training, "_fit_model", side_effect=interrupt_second):
                with self.assertRaises(KeyboardInterrupt):
                    training.train_weather_candidate(*self.inputs, **self.options)
            shutdown.assert_not_called()
            rental_path = self.run_dir / "rental" / "rental_rf.joblib"
            self.assertTrue(rental_path.is_file())
            self.assertFalse((self.run_dir / "return").exists())
            self.assertFalse((self.run_dir / "manifest.json").exists())
            original_rental = rental_path.stat().st_mtime_ns

            def check_artifacts(command, *, check):
                self.assertEqual(command, ["shutdown.exe", "/s", "/t", "0"])
                self.assertTrue(check)
                manifest = training._read_json(self.run_dir / "manifest.json")
                for artifact in [*manifest["models"].values(), manifest["settings"], manifest["evaluation"]]:
                    self.assertEqual(training._sha256(self.run_dir / artifact["path"]), artifact["sha256"])

            shutdown.side_effect = check_artifacts
            with patch.object(training, "_fit_model", wraps=original) as fit:
                result = training.train_weather_candidate(*self.inputs, **self.options)
            self.assertEqual([call.args[3] for call in fit.call_args_list], ["반납"])
            self.assertEqual(rental_path.stat().st_mtime_ns, original_rental)
            self.assertEqual(shutdown.call_count, int(self.options["shutdown_after_success"]))
            self.assertEqual(set(result["manifest"]["models"]), {"rental", "return"})
            evaluation = pd.read_csv(self.run_dir / "evaluation_metrics.csv")
            self.assertEqual(evaluation["모델"].tolist(), [experiment.WEATHER_LAGS] * 2)
            settings = training._read_json(self.run_dir / "training_settings.json")
            self.assertEqual(settings["final_training_rows"], 144)
            self.assertFalse(settings["prior_evaluation"]["final_refit_evaluated"])

    def test_corrupt_model_blocks_shutdown_and_preserves_files(self):
        training.train_weather_candidate(*self.inputs, **{**self.options, "shutdown_after_success": False})
        broken = self.run_dir / "return" / "return_rf.joblib"
        broken.write_bytes(b"damaged")
        with patch.object(training.subprocess, "run") as shutdown, patch.object(training, "_fit_model") as fit:
            with self.assertRaisesRegex(ValueError, "파일 무결성"):
                training.train_weather_candidate(*self.inputs, **self.options)
            shutdown.assert_not_called()
            fit.assert_not_called()
        self.assertEqual(broken.read_bytes(), b"damaged")
        self.assertIn("실행 실패", self.stdout.getvalue())

    def test_changed_evaluation_output_blocks_shutdown(self):
        training.train_weather_candidate(*self.inputs, **{**self.options, "shutdown_after_success": False})
        evaluation_path = self.run_dir / "evaluation_metrics.csv"
        corrupted = pd.read_csv(evaluation_path)
        corrupted.loc[0, "MAE"] = 999
        corrupted.to_csv(evaluation_path, encoding="utf-8-sig", index=False)
        with patch.object(training.subprocess, "run") as shutdown, patch.object(training, "_fit_model") as fit:
            with self.assertRaises(AssertionError):
                training.train_weather_candidate(*self.inputs, **self.options)
            fit.assert_not_called()
            shutdown.assert_not_called()
