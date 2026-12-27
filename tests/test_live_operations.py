import unittest
from concurrent.futures import wait
from datetime import date, datetime, timezone
from threading import Barrier
from unittest.mock import Mock, patch

from utils.live_data_probe import Batch, BikeStockSnapshot, FeedError
from utils.live_operations import (
    CollectionResult,
    LiveOperationsError,
    _collect_backfill_slot,
    collect_and_save_range,
    collect_and_save_day,
    collect_rent_hour,
    collect_stock,
    count_hourly_events,
)


class LiveOperationsTests(unittest.TestCase):
    def test_boundary_events_use_each_event_time_and_station(self):
        rows = [{
            "USE_MIN": "5", "USE_DST": "450", "RENT_DT": "2026-12-17 23:55:00",
            "RTN_DT": "2026-12-18 00:07:00", "RENT_STATION_ID": "ST-A",
            "RETURN_STATION_ID": "ST-B",
        }, {
            "USE_MIN": "0", "USE_DST": "100", "RENT_DT": "2026-12-17 23:00:00",
            "RTN_DT": "2026-12-17 23:05:00", "RENT_STATION_ID": "ST-A",
            "RETURN_STATION_ID": "ST-B",
        }]
        counts = count_hourly_events(rows, {"ST-A", "ST-B"})
        self.assertEqual(counts[(date(2026, 12, 17), 23, "ST-A", "대여")], 1)
        self.assertEqual(counts[(date(2026, 12, 18), 0, "ST-B", "반납")], 1)
        self.assertEqual(sum(counts.values()), 2)

    @patch("utils.live_operations.fetch_all")
    def test_empty_hour_is_confirmed_empty_slot(self, fetch_all):
        fetch_all.return_value = Batch([], 0, True, datetime.now(timezone.utc))
        result = collect_rent_hour(date(2026, 12, 17), 3, "KEY", {"ST-A"})
        self.assertEqual(result.status, "empty")
        self.assertEqual(result.raw_rows, 0)

    @patch("utils.live_operations.fetch_bike_stock_snapshot")
    def test_stock_reads_all_returned_rows_and_preserves_zero(self, fetch_snapshot):
        fetch_snapshot.return_value = BikeStockSnapshot(
            datetime.now(timezone.utc), (3,), 3, 0, (), (), 0,
            {"ST-A": 0, "ST-B": 8}, ("ST-MISSING",),
        )
        _, rows = collect_stock("KEY", {"ST-A", "ST-B", "ST-MISSING"})
        saved = {station: count for _, station, count in rows}
        self.assertEqual(saved, {"ST-A": 0, "ST-B": 8})

    def test_result_keeps_source_slot_separate_from_actual_event_time(self):
        result = CollectionResult(
            date(2026, 12, 17), 23, datetime.now(timezone.utc), datetime.now(timezone.utc), 1,
            ((date(2026, 12, 17), 23, date(2026, 12, 18), 0, "ST-B", "return", 1),),
        )
        self.assertEqual(result.event_rows[0][:4], (date(2026, 12, 17), 23, date(2026, 12, 18), 0))

    @patch("utils.live_operations.collect_and_save_hour")
    def test_day_collection_continues_after_one_slot_failure(self, collect_hour):
        collect_hour.side_effect = [
            LiveOperationsError("temporary failure"),
            CollectionResult(date(2026, 12, 17), 1, datetime.now(timezone.utc), datetime.now(timezone.utc), 1, ()),
        ] + [CollectionResult(date(2026, 12, 17), hour, datetime.now(timezone.utc), datetime.now(timezone.utc), 1, ()) for hour in range(2, 24)]
        successes, failures = collect_and_save_day(date(2026, 12, 17), "KEY", "DB", {"ST-A"})
        self.assertEqual(len(successes), 23)
        self.assertEqual(failures[0][0], 0)

    @patch("utils.live_operations.save_collection")
    @patch("utils.live_operations.collect_rent_hour")
    @patch("utils.live_operations.get_complete_slot_keys")
    def test_range_skips_completed_slots_and_retries_only_missing(self, completed, collect_hour, save):
        completed.return_value = {(date(2026, 12, 17), hour) for hour in range(23)}
        report = collect_and_save_range(
            date(2026, 12, 17), date(2026, 12, 17), "KEY", "DB", {"ST-A"}
        )
        self.assertEqual(collect_hour.call_count, 1)
        save.assert_called_once_with(collect_hour.return_value, "DB")
        self.assertEqual(report["skipped_complete_slots"], 23)
        self.assertEqual(report["saved_slots"], 1)

    @patch("utils.live_operations.save_collection")
    @patch("utils.live_operations.collect_rent_hour")
    @patch("utils.live_operations.get_complete_slot_keys")
    def test_backfill_runs_three_slots_in_parallel_and_isolates_db_failure(self, completed, collect_hour, save):
        day = date(2026, 12, 17)
        completed.return_value = {(day, hour) for hour in range(4, 24)}
        barrier = Barrier(3, timeout=5)

        def collect(source_date, source_hour, *_args, **_kwargs):
            if source_hour < 3:
                barrier.wait()
            now = datetime.now(timezone.utc)
            return CollectionResult(source_date, source_hour, now, now, 1, ())

        collect_hour.side_effect = collect

        def save_slot(result, _database_url):
            if result.source_hour == 1:
                raise RuntimeError("db credentials must not appear")

        save.side_effect = save_slot
        with patch("builtins.print") as progress:
            report = collect_and_save_range(day, day, "KEY", "DB", {"ST-A"})
        self.assertEqual(report["saved_slots"], 3)
        self.assertEqual(report["skipped_complete_slots"], 20)
        self.assertEqual(report["failed_slots"], [(day, 1, "수집 또는 저장 실패 (RuntimeError)")])
        final_message = progress.call_args.args[0]
        self.assertIn("100.0%", final_message)
        self.assertIn("슬롯/분", final_message)
        self.assertIn("예상 잔여 0:00:00", final_message)

    @patch("utils.live_operations.save_collection")
    @patch("utils.live_operations.collect_rent_hour")
    def test_backfill_retries_transient_errors_and_honors_rate_limit_cooldown(self, collect_hour, save):
        requests = Mock()
        requests.stopped.wait.return_value = False
        collect_hour.side_effect = [
            FeedError("HTTP 429", retryable=True, rate_limited=True, retry_after=10),
            FeedError("connection reset", retryable=True),
            Mock(),
        ]
        _collect_backfill_slot(date(2026, 12, 17), 3, "KEY", "DB", {"ST-A"}, requests)

        self.assertEqual(collect_hour.call_count, 3)
        requests.defer.assert_called_once_with(10)
        save.assert_called_once()

    @patch("utils.live_operations.save_collection")
    @patch("utils.live_operations.collect_rent_hour")
    def test_permanent_and_exhausted_errors_are_never_saved(self, collect_hour, save):
        requests = Mock()
        requests.stopped.wait.return_value = False
        for retryable, attempts in [(False, 1), (True, 3)]:
            with self.subTest(retryable=retryable):
                collect_hour.reset_mock()
                collect_hour.side_effect = FeedError("API 오류", retryable=retryable)
                with self.assertRaises(FeedError):
                    _collect_backfill_slot(date(2026, 12, 17), 3, "KEY", "DB", {"ST-A"}, requests)
                self.assertEqual(collect_hour.call_count, attempts)
        save.assert_not_called()

    def test_sequential_and_parallel_backfills_produce_the_same_slot_results(self):
        day = date(2026, 12, 17)
        completed = {(day, hour) for hour in range(4, 24)}
        now = datetime.now(timezone.utc)

        def fetch(_key, _service, _name, args, **_kwargs):
            hour = int(args[1])
            if hour == 0:
                return Batch([], 0, True, now)
            row = {
                "USE_MIN": "20", "USE_DST": "200", "RENT_DT": f"{day} {hour:02d}:00:00",
                "RTN_DT": f"{day} {hour:02d}:20:00",
                "RENT_STATION_ID": "OUT", "RETURN_STATION_ID": "ST-A",
            }
            return Batch([row] * hour, hour, False, now)

        outcomes = []
        for workers in (1, 3):
            with (
                patch("utils.live_operations.get_complete_slot_keys", return_value=completed),
                patch("utils.live_operations.fetch_all", side_effect=fetch),
                patch("utils.live_operations.save_collection") as save,
            ):
                report = collect_and_save_range(day, day, "KEY", "DB", {"ST-A"}, max_workers=workers)
            self.assertEqual(report["saved_slots"], 4)
            slots = [call.args[0] for call in save.call_args_list]
            outcomes.append({slot.source_hour: (slot.status, slot.raw_rows, slot.event_rows) for slot in slots})
        self.assertEqual(outcomes[0], outcomes[1])

    def test_interrupt_stops_new_slots_and_resume_skips_committed_work(self):
        day = date(2026, 12, 17)
        completed = {(day, hour) for hour in range(3, 24)}

        def collect(source_date, source_hour, _api_key, _database_url, _station_ids, requests):
            if source_hour > 0:
                if requests.stopped.wait(5):
                    return
            completed.add((source_date, source_hour))

        with (
            patch("utils.live_operations.get_complete_slot_keys", side_effect=lambda *_: completed.copy()),
            patch("utils.live_operations._collect_backfill_slot", side_effect=collect) as worker,
            patch("utils.live_operations.wait") as wait_for_workers,
        ):
            def interrupt_after_first(*args, **kwargs):
                if wait_for_workers.call_count > 1:
                    raise KeyboardInterrupt()
                return wait(*args, **kwargs)

            wait_for_workers.side_effect = interrupt_after_first
            with self.assertRaises(KeyboardInterrupt):
                collect_and_save_range(day, day, "KEY", "DB", {"ST-A"}, max_workers=1)
            self.assertEqual(completed.intersection({(day, 0), (day, 1), (day, 2)}), {(day, 0)})
            self.assertLessEqual(worker.call_count, 2)

        with (
            patch("utils.live_operations.get_complete_slot_keys", return_value=completed),
            patch("utils.live_operations._collect_backfill_slot") as worker,
        ):
            report = collect_and_save_range(day, day, "KEY", "DB", {"ST-A"}, max_workers=1)
        self.assertEqual([call.args[1] for call in worker.call_args_list], [1, 2])
        self.assertEqual(report["skipped_complete_slots"], 22)


if __name__ == "__main__":
    unittest.main()
