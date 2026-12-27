import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock, patch

import pandas as pd

from utils import live_stock_history as history
from utils.live_dashboard_data import day_inventory
from utils.live_data_probe import FeedError, KST, fetch_bike_stock_snapshot


DAY = pd.Timestamp("2026-12-23", tz="Asia/Seoul")
STOCK_AT = datetime(2026, 12, 23, 10, 15, tzinfo=KST)
PREDICTION = pd.DataFrame({"대여소_ID": ["ST-A", "ST-A", "ST-MISSING"], "기준_시간대": [10, 11, 10]})


def stock_frame(rows):
    frame = pd.DataFrame(rows, columns=history.STOCK_COLUMNS)
    frame["observed_at"] = pd.to_datetime(frame["observed_at"], utc=True).dt.tz_convert("Asia/Seoul")
    return frame


class HourlyStockHistoryTests(unittest.TestCase):
    def test_historical_pages_use_page_size_and_validate_exact_hour(self):
        slot = STOCK_AT - timedelta(days=1, minutes=15)
        first = [{"stationDt": f"{slot:%Y%m%d%H}", "stationId": f"ST-{n}", "parkingBikeTotCnt": "0"}
                 for n in range(1000)]
        final = [{"stationDt": f"{slot:%Y%m%d%H}", "stationId": "ST-1010", "parkingBikeTotCnt": "9"}]

        def page(rows):
            return {"getStationListHist": {"RESULT": {"CODE": "INFO-000"}, "list_total_count": len(rows), "row": rows}}

        getter = Mock(side_effect=[page(first), page(final)])
        snapshot = fetch_bike_stock_snapshot("fixture", {"ST-100", "ST-1010"}, getter=getter, history_at=slot)
        self.assertEqual(snapshot.stocks, {"ST-100": 0, "ST-1010": 9})
        self.assertEqual(snapshot.page_sizes, (1000, 1))
        self.assertIn(f"/1001/2000/{slot:%Y%m%d%H}/", getter.call_args.args[0])
        with self.assertRaisesRegex(FeedError, "시간대"):
            fetch_bike_stock_snapshot("fixture", {"ST-1010"}, getter=Mock(return_value=page(final)),
                                      history_at=slot + timedelta(hours=1))

    def test_gap_planner_checks_only_confirmed_forecast_stations_and_missing_hours(self):
        ten = DAY - pd.Timedelta(days=1) + pd.Timedelta(hours=10)
        eleven = ten + pd.Timedelta(hours=1)
        stock = stock_frame([(STOCK_AT, "ST-A", 2), (ten + pd.Timedelta(minutes=15), "ST-A", 0)])
        archive = stock_frame([(eleven, "ST-A", 4), (DAY, "ST-A", 0)])
        slots = history._missing_slots(stock, archive, PREDICTION, STOCK_AT, STOCK_AT)
        self.assertTrue(slots)
        self.assertEqual({slot.hour for slot in slots}, {10, 11})
        self.assertNotIn(ten, slots)  # Neon contains a real zero for this hour.
        self.assertNotIn(eleven, slots)
        self.assertTrue(all(DAY - pd.Timedelta(days=7) <= slot < DAY for slot in slots))

    def test_live_stock_wins_per_station_hour_and_archive_cannot_change_latest(self):
        prior_hour = DAY - pd.Timedelta(days=1) + pd.Timedelta(hours=10)
        stock = stock_frame([(STOCK_AT, "ST-A", 0), (prior_hour + pd.Timedelta(minutes=30), "ST-A", 5)])
        archive = stock_frame([(prior_hour, "ST-A", 20), (prior_hour, "ST-B", 2),
                               (DAY, "ST-A", 7), (DAY + pd.Timedelta(hours=11), "ST-B", 9)])
        legacy = pd.DataFrame({"정류소_ID": ["ST-A"], "현재재고": [50],
                               "기준시각": [(prior_hour + pd.Timedelta(minutes=45)).tz_localize(None)]})
        latest, observed, midnight, evidence = day_inventory(stock, DAY.tz_localize(None), legacy, archive)
        self.assertEqual(observed, STOCK_AT)
        self.assertEqual(latest.to_dict("records"), [{"station_id": "ST-A", "bike_count": 0}])
        self.assertEqual(midnight.to_dict("records"), [{"station_id": "ST-A", "bike_count": 7}])
        sample = evidence.loc[evidence["기준시각"].dt.normalize().lt(DAY.tz_localize(None))]
        self.assertEqual(dict(zip(sample["정류소_ID"], sample["현재재고"])), {"ST-A": 5, "ST-B": 2})

    def test_existing_history_is_not_fetched_and_failed_slot_is_logged(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        slot = STOCK_AT - timedelta(days=1, minutes=15)
        cur.fetchone.side_effect = [(True,), ("success", STOCK_AT)]
        with patch.object(history, "fetch_bike_stock_snapshot") as get:
            self.assertEqual(history._fetch_and_store_slot(conn, "key", {"ST-A"}, slot, STOCK_AT), "skipped")
            get.assert_not_called()
        cur.fetchone.side_effect = [(True,), None]
        with patch.object(history, "fetch_bike_stock_snapshot", side_effect=FeedError("제한", rate_limited=True)):
            self.assertEqual(history._fetch_and_store_slot(conn, "key", {"ST-A"}, slot, STOCK_AT), "throttled")
        statement, params = cur.execute.call_args.args
        self.assertIn("stock_history_slots", statement)
        self.assertEqual(params[1], "failed")
        self.assertEqual(params[2].obj, {})


if __name__ == "__main__":
    unittest.main()
