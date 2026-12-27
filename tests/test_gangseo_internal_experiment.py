import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from utils.gangseo_internal_experiment import collect_internal_training_csv
from utils.live_data_probe import Batch, FeedError


class GangseoInternalExperimentTests(unittest.TestCase):
    def test_filters_internal_trips_and_resumes_locally_before_publishing(self):
        start = date(2026, 11, 4)
        cohort = [f"ST-{i:03}" for i in range(188)]
        inside, other = cohort[:2]
        master_only = "ST-MASTER"
        now = datetime.now(timezone.utc)

        def ride(departure, arrival, duration="5", distance="200"):
            return {
                "RENT_STATION_ID": departure, "RETURN_STATION_ID": arrival,
                "RENT_DT": "2026-11-03 23:58:00", "RTN_DT": "2026-11-04 00:03:00",
                "USE_MIN": duration, "USE_DST": distance,
            }

        rides = [
            ride(inside, other),
            ride(master_only, inside),
            ride("OUT", inside),
            ride(inside, "OUT"),
            ride(inside, None),
            ride(inside, other, duration="0"),
            ride(inside, other, distance="99"),
        ]
        fail_once = {("2026-11-04", "23")}

        def fetch(_key, _service, _name, args, **_kwargs):
            if args in fail_once:
                fail_once.remove(args)
                raise FeedError("합성 슬롯 실패")
            if args == ("2026-11-03", "23"):
                return Batch(rides, len(rides), False, now)
            return Batch([], 0, True, now)

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            roster = root / "station_ids_v2.csv"
            pd.DataFrame({"station_id": cohort}).to_csv(roster, index=False)
            output = root / "internal.csv"
            with (
                patch("utils.gangseo_internal_experiment.load_gangseo_ids", return_value=set(cohort) | {master_only}),
                patch("utils.live_operations.fetch_all", side_effect=fetch) as api,
                patch("utils.live_operations._connect") as neon,
            ):
                first = collect_internal_training_csv("TEST", start, start, station_ids_path=roster, output_path=output)
                self.assertEqual(len(first["failed_slots"]), 1)
                self.assertEqual(first["saved_slots"], 47)
                self.assertFalse(output.exists())
                api.reset_mock()
                second = collect_internal_training_csv("TEST", start, start, station_ids_path=roster, output_path=output)
                api.assert_called_once()
                self.assertEqual(second["skipped_complete_slots"], 47)
                self.assertEqual(second["output_path"], output)
                self.assertEqual(second["training"].row_count, 188 * 24)
                neon.assert_not_called()
                with self.assertRaises(FileExistsError):
                    collect_internal_training_csv("TEST", start, start, station_ids_path=roster, output_path=output)

            panel = pd.read_csv(output, encoding="utf-8-sig")
            self.assertEqual(set(panel["정류소_ID"]), set(cohort))
            self.assertEqual(set(panel["기준_날짜"]), {"2026-11-04"})
            self.assertEqual(int(panel["대여"].sum()), 0)
            self.assertEqual(int(panel["반납"].sum()), 2)
            midnight = panel[panel["반납"].gt(0)]
            self.assertEqual(set(midnight["정류소_ID"]), {inside, other})
            self.assertTrue(midnight["기준_시간대"].eq(0).all())
