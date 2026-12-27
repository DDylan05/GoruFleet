import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from api import collect_live
from scripts.stage_vercel_collector import stage
from utils import live_operations, scheduled_collection as scheduled
from utils.live_data_probe import FeedError, PageCountChanged, fetch_all


NOW = datetime(2026, 12, 22, 0, 20, tzinfo=scheduled.KST)
HOUR = NOW.replace(minute=0)


class ScheduledCollectionTests(unittest.TestCase):
    def test_rolling_usage_revisits_closed_hours_across_midnight_and_rotates_holes(self):
        recent = [HOUR - timedelta(hours=n) for n in range(1, 5)]
        gap_one, gap_two, gap_three = [HOUR - timedelta(hours=n) for n in range(5, 8)]
        all_slots = {HOUR - index * scheduled.HOUR for index in range(1, 169)}
        covered = all_slots - {gap_one, gap_two, gap_three}
        with patch.object(scheduled, "_recent_steps", return_value=[(gap_one, "failed")]):
            journal = MagicMock()
            journal.cursor.return_value.__enter__.return_value.fetchall.return_value = [
                (hour.astimezone(timezone.utc),) for hour in covered
            ]
            plan = scheduled._rent_slots(journal, HOUR)
        self.assertEqual(plan, recent + [gap_two, gap_three])
        self.assertEqual(plan[0].isoformat(), "2026-12-21T23:00:00+09:00")

    def test_failed_refresh_of_covered_usage_slot_is_retried_past_recent_window(self):
        stale, refreshed = [HOUR - timedelta(hours=n) for n in (5, 6)]
        journal = MagicMock()
        journal.cursor.return_value.__enter__.return_value.fetchall.return_value = [
            (HOUR - index * scheduled.HOUR,) for index in range(1, 169)
        ]
        with patch.object(scheduled, "_recent_steps", return_value=[
            (stale, "failed"), (refreshed, "failed"), (refreshed, "success"),
        ]):
            self.assertEqual(scheduled._rent_slots(journal, HOUR)[4:], [stale])

    def test_aws_has_publication_delay_and_uses_kst_hours(self):
        journal = MagicMock()
        early = NOW.replace(minute=5)
        with patch.object(scheduled, "_recovery_slots", side_effect=lambda recent, *_: recent):
            self.assertEqual(scheduled._observation_slots(journal, early, HOUR),
                             [HOUR - scheduled.HOUR, HOUR - 2 * scheduled.HOUR])
            self.assertEqual(scheduled._observation_slots(journal, NOW, HOUR), [HOUR, HOUR - scheduled.HOUR])

    def test_committed_stock_is_reused_in_same_hour(self):
        journal = MagicMock()
        journal.cursor.return_value.__enter__.return_value.fetchone.return_value = (NOW, 186)
        with patch.object(scheduled, "collect_and_save_stock") as collect:
            result = scheduled._current_stock(journal, "test", HOUR)
        collect.assert_not_called()
        self.assertEqual(result, {"status": "success", "observed_at": NOW.isoformat(),
                                  "matched_stations": 186, "reused": True})

    def test_feeds_continue_after_one_failure_and_forecast_includes_current_hour(self):
        with (
            patch.object(scheduled, "_rent_slots", return_value=[HOUR - scheduled.HOUR, HOUR - 2 * scheduled.HOUR]),
            patch.object(scheduled, "_observation_slots", return_value=[HOUR]),
            patch.object(scheduled, "load_seoul_api_key", return_value="seoul"),
            patch.object(scheduled, "load_gangseo_ids", return_value={"ST-1"}),
            patch.object(scheduled, "load_kma_api_key", return_value="kma"),
            patch.object(scheduled, "load_secret", return_value="end"),
            patch.object(scheduled, "_current_stock", return_value={"status": "success"}) as stock,
            patch.object(scheduled, "collect_and_store_observation", return_value={"status": "success"}) as aws,
            patch.object(scheduled, "collect_and_store_forecast", return_value={"status": "success"}) as forecast,
            patch.object(scheduled, "_collect_rides",
                         side_effect=[FeedError("safe error"), {"status": "empty"}]) as usage,
        ):
            journal = MagicMock()
            self.assertEqual(scheduled._run_feeds(journal, "test", HOUR, NOW, 17, float("inf")), "partial")
        self.assertEqual(usage.call_count, 2)
        stock.assert_called_once_with(journal, "test", HOUR)
        aws.assert_called_once_with("test", "kma", HOUR)
        forecast.assert_called_once_with("test", "kma", scheduled.latest_forecast_issue(NOW), HOUR,
                                         hours=24, rainfall_label="end")
        steps = [call.args[1][0].obj[0] for call in journal.execute.call_args_list]
        self.assertEqual({(step["feed"], step["status"]) for step in steps}, {
            ("stock", "success"), ("usage", "failed"), ("usage", "empty"),
            ("aws", "success"), ("forecast", "success"),
        })

    def test_limits_further_calls_when_throttled_or_over_time(self):
        collect = Mock(side_effect=FeedError("limited", rate_limited=True))
        plan = lambda: ([HOUR, HOUR - scheduled.HOUR], collect)
        journal = MagicMock()
        steps = scheduled._collect_feed(journal, 1, "usage", plan, float("inf"))
        self.assertEqual([step["status"] for step in steps], ["failed", "deferred"])
        collect.assert_called_once()
        collect.reset_mock()
        steps = scheduled._collect_feed(journal, 1, "usage", plan, 0)
        self.assertEqual([step["status"] for step in steps], ["deferred", "deferred"])
        collect.assert_not_called()

    def test_changed_total_restarts_from_first_page_and_saves_only_validated_attempt(self):
        def payload(n, total):
            return {"rentData": {"RESULT": {"CODE": "INFO-000"}, "row": [{} for _ in range(n)],
                                 "list_total_count": total}}

        getter = Mock(side_effect=[payload(2, 3), payload(2, 4), payload(2, 4), payload(2, 4)])
        with (
            patch.object(live_operations, "fetch_all",
                         side_effect=lambda *args, **_: fetch_all(*args, page_size=2, getter=getter)),
            patch.object(live_operations, "save_collection") as save,
            patch.object(scheduled, "sleep") as pause,
        ):
            result, throttled = scheduled._attempt_step(
                lambda slot: scheduled._collect_rides("DB", "TEST", {"ST-1"}, slot), HOUR, float("inf"),
            )
        self.assertFalse(throttled)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["raw_rows"], 4)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["page_count_changes"], [{"page_start": 3, "expected": 3, "reported": 4}])
        self.assertEqual([call.args[0].split("/")[-4] for call in getter.call_args_list], ["1", "3", "1", "3"])
        pause.assert_called_once()
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0].raw_rows, 4)

    def test_changed_total_stops_after_second_failure_or_when_out_of_time(self):
        for deadline, attempts in ((float("inf"), 2), (0, 1)):
            collect = Mock(side_effect=PageCountChanged(1001, 3000, 3001))
            with self.subTest(attempts=attempts), patch.object(scheduled, "sleep"):
                result, _ = scheduled._attempt_step(collect, HOUR, deadline)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error_code"], "page_count_changed")
                self.assertEqual(result["attempts"], attempts)
                self.assertEqual(collect.call_count, attempts)

    def test_partial_weather_counts_as_progress_only_with_usable_rows(self):
        for usable_rows, expected in ((1, "partial"), (0, "failed")):
            def feed_steps(_journal, _run_id, feed, *_):
                if feed == "aws":
                    return [{"status": "partial", "usable_rows": usable_rows}]
                return [{"status": "failed"}]

            with self.subTest(usable_rows=usable_rows), patch.object(scheduled, "_collect_feed", side_effect=feed_steps):
                self.assertEqual(scheduled._run_feeds(None, "DB", HOUR, NOW, 1, float("inf")), expected)

    def test_lock_contention_skips_before_opening_journal(self):
        gate = MagicMock()
        gate.execute.return_value.fetchone.return_value = (False,)
        with (
            patch.object(scheduled, "load_neon_database_url", return_value="dbname=test"),
            patch.object(scheduled, "_connect", return_value=gate) as db,
            patch.object(scheduled, "_run_feeds") as feeds,
        ):
            self.assertEqual(scheduled.run_collection(NOW)["status"], "overlap")
        db.assert_called_once()
        feeds.assert_not_called()

    def test_success_in_same_hour_skips_feeds(self):
        gate, journal = MagicMock(), MagicMock()
        gate.execute.return_value.fetchone.return_value = (True,)
        journal.execute.return_value.fetchone.return_value = (1,)
        with (
            patch.object(scheduled, "load_neon_database_url", return_value="dbname=test"),
            patch.object(scheduled, "_connect", side_effect=[gate, journal]),
            patch.object(scheduled, "_run_feeds") as feeds,
        ):
            self.assertEqual(scheduled.run_collection(NOW)["status"], "duplicate")
        feeds.assert_not_called()
        self.assertTrue(journal.autocommit)

    def test_partial_invocation_records_run_and_remains_retryable(self):
        gate, journal = MagicMock(), MagicMock()
        gate.execute.return_value.fetchone.return_value = (True,)
        steps = [{"feed": "stock", "status": "success"}]
        journal.execute.return_value.fetchone.side_effect = [None, (17,), (NOW, steps, "fixture-branch", "fixture-db")]
        with (
            patch.object(scheduled, "load_neon_database_url", return_value="dbname=test"),
            patch.object(scheduled, "_connect", side_effect=[gate, journal]),
            patch.object(scheduled, "_run_feeds", return_value="partial"),
        ):
            result = scheduled.run_collection(NOW)
        self.assertEqual(result, {"status": "partial", "run_id": 17, "run_hour": HOUR.isoformat(),
                                  "finished_at": NOW.isoformat(), "steps": steps,
                                  "database_target": scheduled.database_target_id("fixture-branch", "fixture-db")})
        self.assertIn("interrupted", journal.execute.call_args_list[0].args[0])


class VercelCollectorTests(unittest.TestCase):
    def test_missing_and_incorrect_secret_fail_closed(self):
        for secret, header in [("", ""), ("scheduled-token", "Bearer invalid")]:
            with self.subTest(secret=bool(secret)):
                request = collect_live.handler.__new__(collect_live.handler)
                request.headers = {"Authorization": header}
                request._respond = Mock()
                with patch.dict(os.environ, {"CRON_SECRET": secret}), patch.object(collect_live, "run_collection") as run_job:
                    request.do_GET()
                run_job.assert_not_called()
                request._respond.assert_called_once_with(401, {"error": "unauthorized"})

    def test_partial_and_failed_collection_have_distinct_http_status(self):
        for status, code in (("partial", 200), ("failed", 503)):
            request = collect_live.handler.__new__(collect_live.handler)
            request.headers = {"Authorization": "Bearer scheduled-token"}
            request._respond = Mock()
            report = {"status": status, "run_id": 17, "steps": [{"feed": "usage", "status": "failed"}]}
            with (
                self.subTest(status=status),
                patch.dict(os.environ, {"CRON_SECRET": "scheduled-token"}),
                patch.object(collect_live, "run_collection", return_value=report),
                patch("builtins.print") as log,
            ):
                request.do_GET()
                request._respond.assert_called_once_with(code, report)
                self.assertEqual(json.loads(log.call_args.args[0]), report)

    def test_staged_deployment_runs_without_models_or_workspace_secrets(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "deploy"
            stage(root)
            files = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
            self.assertEqual({path.split("/")[0] for path in files},
                             {".python-version", "api", "data", "requirements.txt", "utils", "vercel.json"})
            self.assertEqual({path for path in files if path.startswith("api/")}, {"api/collect_live.py"})
            config = json.loads((root / "vercel.json").read_text())
            self.assertNotIn("crons", config)
            self.assertEqual(config["schedules"]["gorufleet-hourly-collection"],
                             {"path": "/api/collect_live", "requestMethod": "GET",
                              "timezone": "Asia/Seoul", "schedule": "15 * * * *"})
            process = run([sys.executable, "-E", "-c",
                           "from api.collect_live import handler; "
                           "from utils.live_data_probe import load_gangseo_ids; assert load_gangseo_ids()"],
                          cwd=root, capture_output=True, text=True, check=False)
            self.assertEqual(process.returncode, 0, process.stderr)


if __name__ == "__main__":
    unittest.main()
