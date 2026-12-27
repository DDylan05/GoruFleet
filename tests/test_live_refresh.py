import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from utils import live_refresh as refresh
from utils import live_analysis
from utils.live_data_probe import KST


STOCK = datetime(2026, 12, 23, 10, 15, tzinfo=KST)
CUTOFF = STOCK + timedelta(minutes=1)
NOW = CUTOFF + timedelta(minutes=1)


class LiveRefreshTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "scheduled"
        self.enterContext(patch.object(refresh, "refresh_root", return_value=self.root))
        self.enterContext(patch.object(refresh, "load_neon_database_url", return_value="dbname=test"))
        self.latest = self.enterContext(patch.object(refresh, "_latest_collection", return_value=(10, CUTOFF, STOCK, "branch1")))

    def test_one_inference_per_collection_and_failed_refresh_retains_publication(self):
        with patch.object(refresh, "_prepare_publication") as predict:
            self.assertEqual(refresh.refresh_once(NOW)["status"], "published")
            publication = refresh.read_publication()
            self.assertEqual(publication.run_id, 10)
            self.assertEqual(publication.cutoff, CUTOFF)
            self.assertTrue(publication.folder.is_dir())
            self.assertEqual(refresh.refresh_once(NOW)["status"], "up_to_date")
            self.assertEqual(predict.call_count, 1)

            self.latest.return_value = (11, CUTOFF + timedelta(minutes=1), STOCK + timedelta(minutes=1), "branch1")
            predict.side_effect = OSError("fixture error")
            self.assertEqual(refresh.refresh_once(NOW)["status"], "failed")
            self.assertEqual(refresh.read_publication(), publication)
            self.assertEqual(refresh.refresh_once(NOW + timedelta(minutes=1))["status"], "retry_wait")
            self.assertEqual(predict.call_count, 2)

    def test_completed_directory_is_reused_after_pointer_write_interruption(self):
        original = refresh._write_json

        def fail_pointer(path, payload):
            if path.name == "active.json":
                raise OSError("fixture publish interruption")
            original(path, payload)

        with (patch.object(refresh, "_prepare_publication") as predict,
              patch.object(refresh, "_validate_publication") as validate):
            with patch.object(refresh, "_write_json", side_effect=fail_pointer):
                self.assertEqual(refresh.refresh_once(NOW)["status"], "failed")
            self.assertIsNone(refresh.read_publication())
            self.assertEqual(refresh.refresh_once(NOW + timedelta(minutes=11))["status"], "published")
            self.assertEqual(predict.call_count, 1)
            validate.assert_called_once()

    def test_stale_and_cross_hour_collection_does_not_load_model(self):
        with patch.object(refresh, "_prepare_publication") as predict:
            self.assertEqual(refresh.refresh_once(NOW + timedelta(hours=2))["status"], "waiting_for_current_stock")
            self.latest.return_value = (10, CUTOFF + timedelta(hours=1), STOCK, "branch1")
            self.assertEqual(refresh.refresh_once(NOW + timedelta(hours=1))["status"], "waiting_for_current_stock")
            predict.assert_not_called()

    def test_hour_rollover_does_not_replace_the_last_publication_until_new_stock(self):
        boundary = STOCK.replace(hour=11, minute=0)
        with patch.object(refresh, "_prepare_publication") as predict:
            self.assertEqual(refresh.refresh_once(NOW)["status"], "published")
            original = refresh.read_publication()
            self.assertEqual(refresh.refresh_once(boundary)["status"], "waiting_for_current_stock")
            self.assertEqual(refresh.read_publication(), original)
            self.assertEqual(predict.call_count, 1)

            new_stock = boundary + timedelta(minutes=15)
            self.latest.return_value = (11, new_stock + timedelta(minutes=1), new_stock, "branch1")
            predict.side_effect = refresh.ForecastNotConnected()
            next_poll = new_stock + timedelta(minutes=2)
            self.assertEqual(refresh.refresh_once(next_poll)["status"], "waiting_for_matching_forecast")
            self.assertEqual(refresh.read_publication(), original)
            predict.side_effect = None
            self.assertEqual(refresh.refresh_once(next_poll + timedelta(minutes=11))["status"], "published")
            self.assertEqual(refresh.read_publication().stock_at, new_stock)
            self.assertEqual(refresh.read_publication().cutoff, new_stock + timedelta(minutes=1))

    def test_model_finishing_after_midnight_cannot_activate_previous_days_run(self):
        midnight = STOCK.replace(hour=0, minute=0) + timedelta(days=1)
        previous = midnight - timedelta(minutes=30)
        with patch.object(refresh, "_prepare_publication") as predict:
            self.latest.return_value = (10, previous, previous - timedelta(minutes=1), "branch1")
            self.assertEqual(refresh.refresh_once(previous + timedelta(minutes=1))["status"], "published")
            active = refresh.read_publication()
            self.latest.return_value = (11, midnight - timedelta(minutes=2), midnight - timedelta(minutes=5), "branch1")
            with patch.object(refresh, "datetime", wraps=datetime) as clock:
                clock.now.side_effect = [midnight - timedelta(minutes=1), midnight]
                self.assertEqual(refresh.refresh_once()["status"], "waiting_for_current_stock")
            self.assertEqual(refresh.read_publication(), active)
            self.assertEqual(predict.call_count, 2)

    def test_new_neon_target_does_not_reuse_a_different_targets_publication(self):
        with patch.object(refresh, "_prepare_publication") as prepare:
            self.assertEqual(refresh.refresh_once(NOW)["status"], "published")
            self.latest.return_value = (10, CUTOFF, STOCK, "branch2")
            self.assertEqual(refresh.refresh_once(NOW)["status"], "published")
            self.assertEqual(refresh.read_publication().database_target, "branch2")
            self.assertIsNone(prepare.call_args.args[1])
        with (
            patch.object(live_analysis, "load_neon_database_url", return_value="dbname=test"),
            patch.object(live_analysis, "check_operations_database", return_value={"database_target": "branch1"}),
            self.assertRaises(live_analysis.OperationsDatabaseMismatch),
        ):
            live_analysis.load_live_analysis(NOW)

    def test_archives_inputs_keeps_zero_and_reuses_elapsed_hour_predictions(self):
        observed = pd.DataFrame({"observed_at": [STOCK], "station_id": ["ST-A"], "bike_count": [0]})
        slots = pd.DataFrame({"day": [STOCK.date()], "hour": [9], "status": ["success"], "updated_at": [CUTOFF]})
        events = pd.DataFrame({"day": [STOCK.date()], "hour": [9], "station_id": ["ST-A"],
                               "rent": [0], "return": [float("nan")], "updated_at": [CUTOFF]})
        weather = pd.DataFrame({"observed_at": [STOCK], "received_at": [CUTOFF], "rain_start_at": [pd.NaT],
                                "기온": [5.], "강수량": [float("nan")], "풍속": [2.], "습도": [55.]})

        def predict(_date, *, as_of, output_dir, database_url):
            self.assertEqual(as_of, CUTOFF)
            latest = pd.DataFrame({"기준_날짜": [STOCK.date()], "대여소_ID": ["ST-A"],
                                   "기준_시간대": [10], "대여예측건수": [4.5]})
            for suffix in (".csv", "_audit.csv"):
                latest.to_csv(output_dir / f"demand_forecast_{STOCK:%Y%m%d}{suffix}", index=False)
            self.assertEqual(database_url, "DB")
            return SimpleNamespace(forecast=latest)

        folder = self.root / "previous"
        folder.mkdir(parents=True)
        previous = refresh.Publication(folder, 9, CUTOFF - timedelta(hours=1), STOCK - timedelta(hours=1))
        for suffix in (".csv", "_audit.csv"):
            pd.DataFrame({"기준_시간대": [9, 10], "대여예측건수": [2.5, 3.5]}).to_csv(
                folder / f"demand_forecast_{STOCK:%Y%m%d}{suffix}", index=False,
            )
        output = self.root / "pending"
        output.mkdir()
        pending = refresh.Publication(output, 10, CUTOFF, STOCK)
        with (
            patch("utils.live_dashboard_data.read_dashboard_window",
                  return_value={"stock": observed, "slots": slots, "events": events}) as read_window,
            patch("utils.live_dashboard_data.read_dashboard_weather", return_value=weather),
            patch("utils.weather_demand_predictor.run_weather_candidate_prediction", side_effect=predict),
            patch.object(refresh, "supplement_stock_history", side_effect=lambda _url, _stock, archive, *_: (archive, [])),
            patch("utils.live_analysis.load_live_analysis", return_value=SimpleNamespace(
                issue=None, reference_rows=pd.DataFrame({"기준_시간대": [10], "예상종료재고": [0]}))),
        ):
            refresh._prepare_publication(pending, previous, "DB")
        self.assertEqual(read_window.call_args.kwargs["as_of"], CUTOFF)
        stock_data, weather_data = refresh.read_published_inputs(pending)
        self.assertEqual(stock_data["stock"].iloc[0]["bike_count"], 0)
        self.assertTrue(pd.isna(stock_data["events"].iloc[0]["return"]))
        self.assertTrue(pd.isna(weather_data.iloc[0]["강수량"]))
        saved = pd.read_csv(pending.forecast_path)
        self.assertEqual(saved["대여예측건수"].tolist(), [2.5, 4.5])
        states = pd.read_csv(output / "reference_rows.csv.gz")
        self.assertEqual(states["예상종료재고"].tolist(), [0])
        self.assertEqual(pd.Timestamp(states.at[0, "observed_at"]), STOCK)
        self.assertEqual(pd.Timestamp(states.at[0, "as_of"]), CUTOFF)


if __name__ == "__main__":
    unittest.main()
