import unittest
from datetime import datetime
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from utils.live_data_probe import Batch, FeedError, KST, fetch_all, request_json, summarize_rent, summarize_stock

SLOT = datetime(2026, 12, 17, 3, tzinfo=KST)
TARGET = {"ST-A", "ST-B"}


def payload(rows, total, service="rentData"):
    return {service: {"RESULT": {"CODE": "INFO-000"}, "row": rows, "list_total_count": str(total)}}


def trip(key, origin, dest, rent="2026-12-17 03:00:00", returned="2026-12-17 04:00:00"):
    return {"BIKE_ID": key, "RENT_STATION_ID": origin, "RETURN_STATION_ID": dest, "RENT_DT": rent, "RTN_DT": returned}


class ProbeTests(unittest.TestCase):
    def test_pagination_and_response_name(self):
        calls = iter([payload([{"id": 1}, {"id": 2}], 3), payload([{"id": 3}], 3)])
        data = fetch_all("TEST", "tbCycleRentData", "rentData", ("2026-12-17", "3"), page_size=2, getter=lambda _: next(calls))
        self.assertEqual(data.reported_count, 3)
        self.assertEqual(len(data.rows), 3)

    def test_changed_count_rejected(self):
        calls = iter([payload([{}, {}], 3), payload([{}, {}], 4)])
        with self.assertRaises(FeedError):
            fetch_all("TEST", "tbCycleRentData", "rentData", page_size=2, getter=lambda _: next(calls))

    def test_short_page_rejected(self):
        with self.assertRaises(FeedError):
            fetch_all("TEST", "tbCycleRentData", "rentData", getter=lambda _: payload([{}], 2))

    def test_empty_is_observation_not_final_count(self):
        data = fetch_all("TEST", "tbCycleRentData", "rentData", getter=lambda _: {"RESULT": {"CODE": "INFO-200"}})
        self.assertTrue(data.no_rows)

    def test_error_does_not_echo_key_or_message(self):
        with self.assertRaises(FeedError) as ctx:
            fetch_all("TEST_SECRET", "tbCycleRentData", "rentData", getter=lambda _: {"RESULT": {"CODE": "ERROR-300", "MESSAGE": "TEST_SECRET"}})
        self.assertNotIn("TEST_SECRET", str(ctx.exception))

    def test_http_throttling_exposes_safe_retry_metadata(self):
        url = "http://example.invalid/TEST_SECRET"
        response = HTTPError(url, 429, "TEST_SECRET", {"Retry-After": "9"}, BytesIO())
        with patch("utils.live_data_probe.urlopen", side_effect=response):
            with self.assertRaises(FeedError) as raised:
                request_json(url)
        self.assertTrue(raised.exception.retryable)
        self.assertTrue(raised.exception.rate_limited)
        self.assertEqual(raised.exception.retry_after, 9)
        self.assertNotIn("TEST_SECRET", str(raised.exception))

    def test_transport_timeout_is_retryable_without_leaking_request_details(self):
        with patch("utils.live_data_probe.urlopen", side_effect=URLError(TimeoutError("TEST_SECRET"))):
            with self.assertRaises(FeedError) as raised:
                request_json("http://example.invalid")
        self.assertTrue(raised.exception.retryable)
        self.assertNotIn("TEST_SECRET", str(raised.exception))

    def test_seoul_server_failure_is_retryable_but_page_limit_error_is_permanent(self):
        for code, should_retry in [("ERROR-600", True), ("ERROR-336", False)]:
            with self.subTest(code=code), self.assertRaises(FeedError) as raised:
                fetch_all("TEST", "tbCycleRentData", "rentData", getter=lambda _: {"RESULT": {"CODE": code}})
            self.assertEqual(raised.exception.retryable, should_retry)

    def test_boundary_flows_and_return_crosses_hour(self):
        rows = [trip("T1", "ST-A", "ST-B"), trip("T2", "ST-A", "ST-OUT"),
                trip("T3", "ST-OUT", "ST-B"), trip("T4", "ST-OUT", "ST-OUT"),
                trip("T5", "ST-A", "", returned="")]
        results, keys = summarize_rent(Batch(rows, 5, False, SLOT), SLOT, TARGET)
        self.assertEqual(results["반납 확인"], 4)
        self.assertEqual(results["반납 정보 미확인"], 1)
        self.assertEqual(results["강서구 내부 이동"], 1)
        self.assertEqual(results["강서구 출발 외부 도착"], 1)
        self.assertEqual(results["외부 출발 강서구 도착"], 1)
        self.assertEqual(len(keys), 5)
        self.assertEqual(results["최신 반납"], "2026-12-17T04:00:00+09:00")

    def test_duplicate_and_wrong_hour_visible(self):
        row = trip("T1", "ST-A", "ST-B")
        results, _ = summarize_rent(Batch([row, row, trip("T2", "ST-A", "ST-B", rent="2026-12-17 02:00:00")], 3, False, SLOT), SLOT, TARGET)
        self.assertEqual(results["중복"], 1)
        self.assertEqual(results["요청 시간 외 대여"], 1)

    def test_missing_stock_is_not_zero(self):
        rows = [{"stationId": "ST-A", "parkingBikeTotCnt": "0"}, {"stationId": "ST-OUT", "parkingBikeTotCnt": "12"}]
        result = summarize_stock(Batch(rows, 2, False, SLOT), TARGET)
        self.assertEqual(result["정상 재고 확인 정류소"], 1)
        self.assertEqual(result["재고 미확인 정류소"], 1)
        self.assertEqual(result["확인된 대상 재고 합계"], 0)


if __name__ == "__main__":
    unittest.main()
