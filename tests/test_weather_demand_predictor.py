import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from utils import weather_demand_predictor as predictor
from utils.kma_weather import Amount, HOUR, KST, WeatherError, WeatherHour
from utils.operations_simulator import load_prediction_data
from utils.weather_prediction_inputs import ForecastInput, select_forecasts, usage_features


class WeatherDemandPredictorTests(unittest.TestCase):
    def setUp(self):
        self.cutoff = datetime(2026, 12, 22, 10, 30, tzinfo=KST)
        self.target = self.cutoff.replace(minute=0)

    def weather(self, target, issued, received, *, temperature=8.0, recorded=None, rain_offset=0):
        return ForecastInput(target, issued, received, target + rain_offset * HOUR, target + (rain_offset + 1) * HOUR,
                             (temperature, 1.5, 2.0, 55.0), "neon_forecast", recorded)

    def test_uses_only_visible_latest_revisions_and_older_complete_cycle(self):
        previous = self.weather(self.target, self.target - 5 * HOUR, self.target - HOUR)
        issued = self.target - 2 * HOUR
        original = self.weather(self.target, issued, self.target - HOUR)
        mismatched_window = self.weather(self.target, issued, self.target, rain_offset=1)
        delayed_storage = self.weather(self.target, issued, self.target, recorded=self.cutoff + HOUR)
        late_receipt = self.weather(self.target, issued, self.cutoff + HOUR)
        rows = [previous, original, mismatched_window, delayed_storage, late_receipt]
        ranked = select_forecasts(rows, [self.target], self.cutoff)
        self.assertEqual(ranked[self.target], [mismatched_window, previous])
        features = predictor._weather_fields(pd.DataFrame({"target_at": [self.target]}), rows, self.cutoff)
        self.assertEqual(features.at[0, "weather_status"], "older_complete_forecast")
        self.assertEqual(features.at[0, "weather_issued_at"], previous.issued)

    def test_lag_distinguishes_closed_coverage_unknown_and_known_zero(self):
        grid = pd.DataFrame({"target_at": [self.target, self.target, self.target + 24 * HOUR],
                             "대여소_ID": ["ST-A", "ST-B", "ST-A"]})
        lag_days = [(self.target - HOUR * offset).date() for offset in (24, 48, 168, 192)]
        slots = pd.DataFrame([
            (day, hour, "success", self.cutoff + HOUR if day == lag_days[0] and hour == 23 else self.cutoff - HOUR)
            for day in lag_days for hour in range(24)
        ], columns=["source_date", "source_hour", "status", "last_success_at"])
        counts = [(lag_days[0], 10, "ST-A", "rent", 99), (lag_days[2], 10, "ST-A", "return", 4)]
        features, status = usage_features(grid, slots, counts, self.cutoff)
        self.assertEqual(features["대여_lag_24h"].tolist(), [-1, -1, -1])
        self.assertEqual(features["반납_lag_168h"].iloc[:2].tolist(), [4, 0])
        self.assertEqual(status["lag_24h_status"].tolist(), ["source_days_incomplete", "source_days_incomplete", "hour_not_closed"])

    def test_live_forecast_retries_previous_issue_with_real_receipt_metadata(self):
        notes = []

        def fetch(api_key, issued, start, *, hours, rainfall_label):
            self.assertEqual(rainfall_label, "end")
            if issued.hour == 8:
                raise WeatherError("일시 오류")
            return [WeatherHour(
                target_at=start, issued_at=issued, received_at=self.cutoff + HOUR / 60,
                temperature_c=8, wind_m_s=2, humidity_pct=55, precipitation=Amount("1.5", "exact", 1.5),
                rain_start_at=start, rain_end_at=start + HOUR, raw={}, quality=(),
            )]

        with patch.object(predictor, "load_kma_api_key", return_value="TEST"), patch.object(predictor, "fetch_forecast", side_effect=fetch):
            rows = predictor._fetch_live_weather([self.target], self.cutoff, "end", notes)
        self.assertEqual(rows[0].issued.hour, 5)
        self.assertTrue(notes[0].startswith("kma_api_failed"))
        self.assertFalse(select_forecasts(rows, [self.target], self.cutoff))
        self.assertTrue(select_forecasts(rows, [self.target], self.cutoff + HOUR / 60))

    def test_replay_mixes_candidate_and_fallback_in_standard_csv(self):
        stored = [self.weather(self.target, self.target - 2 * HOUR, self.target - HOUR)]
        candidate = SimpleNamespace(
            stations={"ST-A", "ST-B"},
            settings={"version": "candidate", "final_training_end": "2026-12-17", "rf_params": {"n_estimators": 3}},
            model_file=lambda target, as_of: (Path(f"candidate_{target}"), "verified"),
        )

        def fake_predict(path, target, features, stations, **kwargs):
            if "candidate" in path.name:
                self.assertTrue(features["대여_lag_24h"].eq(-1).all())
                self.assertTrue(features["강수량"].eq(1.5).all())
                return np.repeat(4., len(features)), {"target": target}
            self.assertNotIn("강수량", features)
            return np.repeat(2., len(features)), {"target": target}

        with (
            TemporaryDirectory() as directory,
            patch.object(predictor, "Candidate", return_value=candidate),
            patch.object(predictor, "datetime") as clock,
            patch.object(predictor, "fetch_forecast") as api,
            patch.object(predictor, "load_neon_database_url", return_value="TEST"),
            patch.object(predictor, "read_stored_forecasts", return_value=stored),
            patch.object(predictor, "read_recent_usage", return_value=(pd.DataFrame(), [])),
            patch.object(predictor, "get_latest_model_paths", return_value=(Path("base_rent"), Path("base_return"), {"model_version": "base"})),
            patch.object(predictor, "_model_predict", side_effect=fake_predict),
        ):
            clock.now.return_value = self.cutoff + HOUR
            result = predictor.run_weather_candidate_prediction("2026-12-22", hours=[9, 10, 11], as_of=self.cutoff, output_dir=directory)
            api.assert_not_called()
            forecast = load_prediction_data(result.forecast_path)
            self.assertEqual(forecast.groupby("기준_시간대")["대여예측건수"].first().to_dict(), {10: 4, 11: 2})
            self.assertEqual(set(result.audit["model_version"]), {"candidate", "base"})
            self.assertEqual(set(result.audit["run_mode"]), {"replay"})
            self.assertEqual(set(result.audit["lag_24h_status"]), {"source_days_incomplete"})
            self.assertTrue((Path(directory) / "demand_forecast_20261222_audit.csv").is_file())
