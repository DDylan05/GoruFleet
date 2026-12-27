import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from utils import kma_weather as weather


MIDNIGHT = datetime(2026, 12, 21, tzinfo=weather.KST)
ISSUED = MIDNIGHT - timedelta(hours=1)
RECEIVED = MIDNIGHT + timedelta(minutes=15)


def item(at, category, value):
    return {
        "baseDate": "20261220", "baseTime": "2300", "fcstDate": at.strftime("%Y%m%d"),
        "fcstTime": at.strftime("%H%M"), "nx": 57, "ny": 127,
        "category": category, "fcstValue": value,
    }


def forecast(at, rain):
    return [item(at, category, value) for category, value in {
        "TMP": "-2", "REH": "65", "WSD": "1.4", "PCP": rain,
        "SNO": "1.0~5.0cm", "POP": "40", "PTY": "1",
    }.items()]


class KmaWeatherTests(unittest.TestCase):
    def test_precipitation_exact_range_bounds_missing_and_qualitative(self):
        for raw, kind, value, low, high in [
            ("강수없음", "none", 0, 0, 0),
            ("1.0㎜ 미만", "below", 0.5, 0, 1),
            ("<1 mm", "below", 0.5, 0, 1),
            ("1.5 mm", "exact", 1.5, 1.5, 1.5),
            ("30.0mm∼50.0mm", "range", 40, 30, 50),
            ("50.0mm 이상", "at_least", 50, 50, None),
            ("≥50mm", "at_least", 50, 50, None),
            ("미량", "trace", None, None, None),
            ("강한 비", "unknown", None, None, None),
            ("50~30mm", "unknown", None, None, None),
            ("-99.00", "missing", None, None, None),
            ("-", "missing", None, None, None),
            (None, "missing", None, None, None),
        ]:
            with self.subTest(raw=raw):
                rain = weather.parse_precipitation(raw)
                self.assertEqual((rain.raw, rain.kind, rain.value, rain.lower, rain.upper), (raw, kind, value, low, high))

    def test_aws_uses_hourly_accumulation_and_checks_midnight_window(self):
        text = (
            "#START\n# YYYYMMDDHHMI STN TA WS RN_DAY RN_HR1 RN_HR1_MI HM\n"
            "202612210000 404 -2 1.4 15 2.5 60 65\n#END"
        )
        row = weather.parse_aws_hour(text, MIDNIGHT, RECEIVED)
        self.assertTrue(row.complete)
        self.assertEqual(row.received_at, RECEIVED)
        self.assertEqual(row.precipitation.value, 2.5)
        self.assertEqual((row.rain_start_at, row.rain_end_at), (ISSUED, MIDNIGHT))
        signed = weather.parse_aws_hour(text.replace(" 60 65", " -60 65"), MIDNIGHT, RECEIVED)
        self.assertTrue(signed.complete)
        self.assertEqual(signed.rain_start_at, ISSUED)
        partial = weather.parse_aws_hour(text.replace(" 60 65", " 45 -99.9"), MIDNIGHT, RECEIVED)
        self.assertFalse(partial.complete)
        self.assertIsNone(partial.rain_start_at)
        self.assertIn("rain_window_mismatch", partial.quality)
        self.assertIn("humidity_unusable", partial.quality)
        with self.assertRaisesRegex(weather.WeatherError, "요청한 정시"):
            weather.parse_aws_hour(text, MIDNIGHT + weather.HOUR, RECEIVED)

    def test_aws_compact_hourly_schema_keeps_measured_zero_and_preserves_missing_rain(self):
        text = (
            "# YYMMDDHHMI STN TA WD WS RN_DAY RN_HR1 HM PA PS\n"
            "202612210000 404 4.3 21.9 0.6 0.0 0.0 69.2 1029.6 1030.8"
        )
        observed = weather.parse_aws_hour(text, MIDNIGHT, RECEIVED)
        self.assertTrue(observed.complete)
        self.assertEqual(observed.quality, ())
        self.assertEqual(observed.precipitation.value, 0)
        self.assertEqual((observed.rain_start_at, observed.rain_end_at), (ISSUED, MIDNIGHT))
        missing = weather.parse_aws_hour(text.replace("0.0 69.2", "-99.9 69.2"), MIDNIGHT, RECEIVED)
        self.assertTrue(missing.usable)
        self.assertFalse(missing.complete)
        self.assertIsNone(missing.precipitation.value)
        self.assertEqual(missing.quality, ("precipitation_unusable",))

    def test_forecast_preserves_three_times_and_aligns_only_accumulated_fields(self):
        items = forecast(MIDNIGHT, "강수없음") + forecast(MIDNIGHT + weather.HOUR, "30~50mm")
        options = {"hours": 1, "received_at": RECEIVED}
        start, = weather.parse_forecast_items(items, ISSUED, MIDNIGHT, rainfall_label="start", **options)
        end, = weather.parse_forecast_items(items, ISSUED, MIDNIGHT, rainfall_label="end", **options)
        self.assertEqual(start.precipitation.value, 0)
        self.assertEqual(end.precipitation.value, 40)
        self.assertEqual((end.issued_at, end.target_at, end.received_at), (ISSUED, MIDNIGHT, RECEIVED))
        self.assertEqual((end.rain_start_at, end.rain_end_at), (MIDNIGHT, MIDNIGHT + weather.HOUR))
        self.assertEqual(end.snowfall.value, 3)
        self.assertEqual(end.temperature_c, -2)
        missing, = weather.parse_forecast_items(items[:7], ISSUED, MIDNIGHT, rainfall_label="end", **options)
        self.assertFalse(missing.complete)
        self.assertIsNone(missing.precipitation.value)
        self.assertIsNone(missing.rain_end_at)
        self.assertIn("precipitation_unusable", missing.quality)

    def test_forecast_rejects_mixed_issues_and_conflicting_duplicates(self):
        rows = forecast(MIDNIGHT, "강수없음")
        with self.assertRaisesRegex(weather.WeatherError, "서로 다릅니다"):
            weather.parse_forecast_items(
                rows + [item(MIDNIGHT, "PCP", "9mm")], ISSUED, MIDNIGHT, hours=1, rainfall_label="start",
            )
        rows[0]["baseTime"] = "2000"
        with self.assertRaisesRegex(weather.WeatherError, "발표 시각"):
            weather.parse_forecast_items(rows, ISSUED, MIDNIGHT, hours=1, rainfall_label="start")

    def test_forecast_fetches_all_pages_and_uses_last_response_receipt(self):
        items = forecast(MIDNIGHT, "강수없음")
        filler = item(MIDNIGHT + weather.HOUR, "TMP", "1")
        first, second = [filler] * 1000, items

        def payload(page, page_items, total=1007):
            return json.dumps({"response": {
                "header": {"resultCode": "00"},
                "body": {"pageNo": page, "totalCount": total, "items": {"item": page_items}},
            }})

        with patch.object(weather, "_get_text", side_effect=[
            (payload(1, first), RECEIVED - timedelta(seconds=2)), (payload(2, second), RECEIVED),
        ]) as get:
            row, = weather.fetch_forecast("TEST", ISSUED, MIDNIGHT, hours=1, rainfall_label="start")
        self.assertEqual([call.args[1]["pageNo"] for call in get.call_args_list], [1, 2])
        self.assertEqual(row.received_at, RECEIVED)
        self.assertTrue(row.complete)
        with (
            patch.object(weather, "_get_text", side_effect=[(payload(1, first), RECEIVED),
                                                            (payload(2, second, total=1008), RECEIVED)]),
            self.assertRaisesRegex(weather.WeatherError, "불완전"),
        ):
            weather.fetch_forecast("TEST", ISSUED, MIDNIGHT, hours=1, rainfall_label="start")
