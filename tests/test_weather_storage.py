import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from api import collect_weather
from utils import kma_weather as weather
from utils import weather_storage as store


class WeatherStorageTests(unittest.TestCase):
    def setUp(self):
        self.target = datetime(2026, 12, 21, 0, tzinfo=weather.KST)
        self.issued = self.target - weather.HOUR
        self.received = self.target + timedelta(minutes=7)
        self.row = weather.WeatherHour(
            target_at=self.target, issued_at=self.issued, received_at=self.received, grid=(57, 127),
            temperature_c=-2, wind_m_s=1.4, humidity_pct=65, precipitation=weather.parse_precipitation("1mm 미만"),
            rain_start_at=self.target, rain_end_at=self.target + weather.HOUR, quality=(), raw={"PCP": "1mm 미만"},
        )

    def test_explicit_initialization_uses_only_weather_namespace(self):
        with patch.object(store, "_connect") as connect:
            store.initialize_weather_database("TEST")
        cur = connect.return_value.cursor.return_value.__enter__.return_value
        schema = cur.execute.call_args.args[0]
        self.assertIn("CREATE SCHEMA IF NOT EXISTS gorufleet_weather", schema)
        self.assertNotIn("public.", schema)
        self.assertNotRegex(schema, r"\b(DROP|ALTER|TRUNCATE|DELETE)\b")

    def test_forecast_insert_preserves_issue_target_receipt_and_skips_duplicate(self):
        cursor = MagicMock()
        cursor.rowcount = 0  # No inserted row when PostgreSQL finds an identical latest payload.
        inserted = store._insert_weather_hour(cursor, "forecast", self.row)
        sql, params = cursor.execute.call_args.args
        self.assertIn("IS DISTINCT FROM", sql)
        self.assertIn("received_at <= %s", sql)
        self.assertIn("ON CONFLICT DO NOTHING", sql)
        self.assertEqual(params[:5], (57, 127, self.issued, self.target, self.received))
        self.assertEqual(inserted, 0)

    def test_fetch_failure_records_run_and_retry_can_succeed(self):
        with (
            patch.object(store, "_connect") as connect,
            patch.object(store, "fetch_forecast", side_effect=[weather.WeatherError("일시적 오류"), [self.row]]),
        ):
            cur = connect.return_value.cursor.return_value.__enter__.return_value
            cur.rowcount = 1
            first = store.collect_and_store_forecast("DB", "TEST", self.issued, self.target, rainfall_label="start")
            first_queries = [call.args[0] for call in cur.execute.call_args_list]
            self.assertEqual(len(first_queries), 1)
            self.assertIn("INSERT INTO gorufleet_weather.collection_runs", first_queries[0])
            second = store.collect_and_store_forecast("DB", "TEST", self.issued, self.target, rainfall_label="start")
            self.assertEqual(first["status"], "failed")
            self.assertEqual(second["status"], "success")
            self.assertEqual(second["inserted_rows"], 1)

    def test_partial_weather_reports_quality_and_preserves_valid_values(self):
        row = replace(self.row, humidity_pct=None, quality=("humidity_unusable",))
        with patch.object(store, "_connect") as connect:
            cur = connect.return_value.cursor.return_value.__enter__.return_value
            cur.rowcount = 1
            result = store._store_run("DB", "forecast", {}, self.received, [row], None)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["complete_rows"], 0)
        self.assertEqual(result["usable_rows"], 1)
        self.assertEqual(result["quality_counts"], {"humidity_unusable": 1})
        self.assertEqual(result["inserted_rows"], 1)

    def test_schedule_does_not_skip_forecast_when_aws_fails(self):
        with (
            patch.dict("os.environ", {"KMA_FORECAST_RAINFALL_LABEL": "start"}),
            patch.object(collect_weather, "load_kma_api_key", return_value="TEST"),
            patch.object(collect_weather, "load_neon_database_url", return_value="DB"),
            patch.object(collect_weather, "collect_and_store_observation", return_value={"status": "failed"}),
            patch.object(collect_weather, "collect_and_store_forecast", return_value={"status": "success"}) as fcst,
        ):
            result = collect_weather.run_collection(self.received)
        self.assertEqual(result["forecast_issued_at"], self.issued.isoformat())
        self.assertEqual(len(result["observations"]), 2)
        self.assertEqual(fcst.call_args.args[3], self.target + weather.HOUR)
