import unittest
from functools import partial
from unittest.mock import Mock, patch

from utils.live_data_probe import FeedError, fetch_bike_stock_snapshot
from utils.live_operations import collect_and_save_stock, collect_stock
from utils.live_stock import fetch_gangseo_stock


def payload(rows, total=None):
    return {"rentBikeStatus": {"RESULT": {"CODE": "INFO-000"},
                               "list_total_count": len(rows) if total is None else total, "row": rows}}


def stations(start, end):
    return [{"stationId": f"TEST-{index}", "parkingBikeTotCnt": "1"} for index in range(start, end)]


class LiveStockTests(unittest.TestCase):
    def test_three_pages_with_page_local_counts_collect_all_2735_stations(self):
        pages = [stations(0, 1000), stations(1000, 2000), stations(2000, 2735)]
        pages[-1][-1]["parkingBikeTotCnt"] = "0"
        getter = Mock(side_effect=[payload(page) for page in pages])
        targets = {f"TEST-{index}" for index in range(185)} | {"TEST-2734", "ST-1069", "ST-2555"}
        snapshot = fetch_bike_stock_snapshot("TEST", targets, getter=getter)

        self.assertEqual(snapshot.page_sizes, (1000, 1000, 735))
        self.assertEqual(snapshot.unique_station_count, 2735)
        self.assertEqual(snapshot.duplicate_rows, 0)
        self.assertEqual(len(snapshot.stocks), 186)
        self.assertEqual(snapshot.stocks["TEST-2734"], 0)
        self.assertEqual(snapshot.unconfirmed_station_ids, ("ST-1069", "ST-2555"))
        self.assertEqual([call.args[0].split("/bikeList/")[1] for call in getter.call_args_list],
                         ["1/1000", "1001/2000", "2001/3000"])

    def test_both_collectors_share_deduplication_and_unknown_handling(self):
        first_page = stations(0, 998) + [
            {"stationId": "ST-A", "parkingBikeTotCnt": "5"},
            {"stationId": "ST-B", "parkingBikeTotCnt": "9"},
        ]
        later_rows = [
            {"stationId": "ST-A", "parkingBikeTotCnt": "6"},
            {"stationId": "ST-B", "parkingBikeTotCnt": "9"},
            {"stationId": "ST-ZERO", "parkingBikeTotCnt": "0"},
            {"stationId": "ST-INVALID", "parkingBikeTotCnt": -1},
        ]
        targets = {"ST-A", "ST-B", "ST-ZERO", "ST-INVALID", "ST-MISSING"}
        for module, collect in (("utils.live_operations", collect_stock), ("utils.live_stock", fetch_gangseo_stock)):
            with self.subTest(module=module):
                getter = Mock(side_effect=[payload(first_page), payload(later_rows)])
                with (
                    patch(f"{module}.fetch_bike_stock_snapshot", partial(fetch_bike_stock_snapshot, getter=getter)),
                    self.assertLogs("utils.live_data_probe", level="WARNING") as logs,
                ):
                    observed, rows = collect("TEST", targets)
                self.assertEqual(rows, [(observed, "ST-B", 9), (observed, "ST-ZERO", 0)])
                self.assertIn("중복 행 2건", " ".join(logs.output))
                self.assertIn("재고 수량 충돌 1개", " ".join(logs.output))

    def test_failed_later_page_never_reaches_neon_save(self):
        for later_page in [
            {"RESULT": {"CODE": "ERROR-500", "MESSAGE": "TEST_SECRET"}},
            {"RESULT": {"CODE": "INFO-200"}},
            payload([], 123),
            {"rentBikeStatus": {"RESULT": {"CODE": "INFO-000"}, "list_total_count": 0}},
        ]:
            with self.subTest(page=later_page):
                getter = Mock(side_effect=[payload(stations(0, 1000)), later_page])
                with (
                    patch("utils.live_operations.fetch_bike_stock_snapshot",
                          partial(fetch_bike_stock_snapshot, getter=getter)),
                    patch("utils.live_operations.save_stock_snapshot") as save,
                    self.assertRaisesRegex(FeedError, "2페이지") as exc,
                ):
                    collect_and_save_stock("TEST", "DB", {"TEST-1"})
                save.assert_not_called()
                self.assertNotIn("TEST_SECRET", str(exc.exception))

    def test_page_cap_fails_if_final_page_is_full(self):
        getter = Mock(side_effect=[payload(stations(0, 1000)), payload(stations(1000, 2000))])
        with self.assertRaisesRegex(FeedError, "페이지 상한"):
            fetch_bike_stock_snapshot("TEST", {"TEST-1"}, max_pages=2, getter=getter)
        self.assertEqual(getter.call_count, 2)

    def test_explicit_normal_empty_page_ends_an_exact_multiple(self):
        getter = Mock(side_effect=[payload(stations(0, 1000)), payload([])])
        snapshot = fetch_bike_stock_snapshot("TEST", {"TEST-1"}, getter=getter)
        self.assertEqual(snapshot.page_sizes, (1000, 0))
        self.assertEqual(snapshot.stocks, {"TEST-1": 1})

    def test_repeated_full_page_cannot_publish_an_incomplete_snapshot(self):
        first = payload(stations(0, 1000))
        getter = Mock(side_effect=[first, first])
        with (
            self.assertLogs("utils.live_data_probe", level="WARNING") as logs,
            self.assertRaisesRegex(FeedError, "신규 정류소"),
        ):
            fetch_bike_stock_snapshot("TEST", {"TEST-1"}, getter=getter)
        self.assertIn("중복 행 1000건", " ".join(logs.output))
