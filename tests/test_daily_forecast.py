import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from utils import daily_forecast as daily, live_refresh
from utils.live_data_probe import KST
from utils.live_inventory import forecast_inventory


class DailyForecastTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(daily.demand_predictor, "WEATHER_PREDICTION_DIR", self.parent))
        self.enterContext(patch.object(daily, "load_neon_database_url", return_value="fixture"))
        self.enterContext(patch.object(daily, "check_operations_database", return_value={"database_target": "branch"}))
        self.model = self.enterContext(patch("utils.weather_demand_predictor.run_weather_candidate_prediction",
                                             side_effect=self.predict))
        self.day = pd.Timestamp(datetime.now(KST).date() + timedelta(days=1))
        self.start = self.day.tz_localize(KST)
        self.frame = pd.MultiIndex.from_product([[f"ST-{i}" for i in range(188)], range(24)],
                                                names=daily.KEYS).to_frame(index=False)
        self.frame = self.frame.assign(기준_날짜=self.day, 대여예측건수=4, 반납예측건수=2)

    def test_invalid_hour_or_duplicate_is_not_a_complete_day(self):
        self.assertFalse(daily.complete_day(self.frame.assign(기준_시간대=0), self.day))
        self.frame.loc[0, "기준_시간대"] = 24
        self.assertFalse(daily.complete_day(self.frame, self.day))

    def predict(self, day, *, output_dir, **kwargs):
        path = daily.forecast_path(output_dir, self.day)
        self.frame.to_csv(path, index=False)
        audit = self.frame[daily.KEYS].assign(기준_날짜=day, as_of=datetime.now(KST), model_version="fixture",
                                               weather_source="kma_api", usage_source="neon")
        audit.to_csv(path.with_name(path.stem + "_audit.csv"), index=False)

    def test_baseline_survives_restart_and_reuses_stock_without_inference(self):
        folder = daily.generate_baseline()
        data = daily.read_baseline(self.day, "branch", self.start)
        self.assertEqual(len(data), 4512)
        self.assertTrue(daily.read_baseline(self.day, "unrelated", self.start).empty)
        self.assertTrue(daily.read_baseline(self.day, "branch", self.start - timedelta(days=2)).empty)
        self.assertEqual(daily.generate_baseline(), folder)
        stock_at = self.start + timedelta(hours=14, minutes=30)
        pending = self.parent / "pending"
        pending.mkdir()
        publication = live_refresh.Publication(pending, 3, stock_at + timedelta(minutes=1), stock_at, "branch")
        forecast = live_refresh.reuse_forecast(publication, None)
        self.assertEqual(len(forecast), 1880)
        self.assertEqual(forecast["기준_시간대"].min(), 14)
        projected = forecast_inventory(forecast, pd.DataFrame({"station_id": ["ST-1"], "bike_count": [0]}), stock_at)
        self.assertEqual(projected.at[0, "수요반영비율"], .5)
        self.assertEqual(projected.at[0, "예상_미충족대여수요"], 2)
        self.assertEqual(len(daily.read_baseline(self.day, "branch", self.start)), 4512)
        self.model.assert_called_once()

    def test_incomplete_baseline_is_never_published(self):
        self.frame = self.frame.iloc[:-1]
        with self.assertRaises(ValueError):
            daily.generate_baseline()
        self.assertFalse(daily.day_path(self.day, "branch").exists())

    def test_hourly_revision_must_precede_the_hour_for_evaluation(self):
        daily.generate_baseline()
        start = self.start + timedelta(hours=8)
        root = live_refresh.refresh_root()
        run = root / f"run-branch-1-{start:%Y%m%d%H%M%S%f}"
        run.mkdir(parents=True)
        self.frame.assign(대여예측건수=9).to_csv(daily.forecast_path(run, self.day), index=False)
        (run / "publication.json").write_text(json.dumps({"published_at": start.isoformat(),
                                                         "database_target": "branch"}), encoding="utf-8")
        now = start + timedelta(hours=3)
        analysis = SimpleNamespace(day=self.day, reference_at=now,
                                   publication=live_refresh.Publication(root / "current", 2, now, now, "branch"),
                                   events=pd.DataFrame({"hour": [7, 8, 9, 10, 11], "station_id": ["ST-1"] * 5,
                                                        "rent": [9, 0, 3, None, 99], "return": [1, None, 0, 1, 2]}))
        data = daily.eligible_forecasts(analysis, daily.baseline_for(analysis))
        pairs = daily.recent_pairs(analysis, data)
        self.assertEqual(pairs["대여예측건수"].tolist(), [4, 9, 9])
        self.assertEqual(daily.paired_totals(pairs), [3, 13, 1, 4])

    def test_independent_stock_refresh_then_single_model_upgrade(self):
        daily.generate_baseline()
        stock = (self.start + timedelta(hours=5, minutes=15)).to_pydatetime()
        with (patch.object(live_refresh, "load_neon_database_url", return_value="dbname=fixture"),
              patch.object(live_refresh, "_latest_collection", return_value=(1, stock, stock, "branch")),
              patch.object(live_refresh, "_prepare_publication") as prepare):
            self.assertEqual(live_refresh.refresh_once(stock, predict_every_hours=3)["status"], "published")
            self.assertTrue(prepare.call_args.kwargs["stock_only"])
            self.assertEqual(live_refresh.refresh_once(stock, stock_only=True)["status"], "up_to_date")
            self.assertEqual(live_refresh.refresh_once(stock)["status"], "published")
            self.assertFalse(prepare.call_args.kwargs["stock_only"])
            self.assertEqual(live_refresh.refresh_once(stock)["status"], "up_to_date")
            self.assertEqual(prepare.call_count, 2)
