import unittest
from datetime import date, timedelta

import pandas as pd

from utils.live_operations import LiveOperationsError
from utils.live_training_data import build_training_frame, compare_training_stations


def complete_slots(start: date, days: int) -> pd.DataFrame:
    rows = []
    for offset in range(days):
        current = start + timedelta(days=offset)
        rows.extend({"source_date": current, "source_hour": hour, "status": "success"} for hour in range(24))
    return pd.DataFrame(rows)


class LiveTrainingDataTests(unittest.TestCase):
    def test_audit_compares_ids_and_uses_only_positive_usage_as_training_evidence(self):
        day = date(2026, 12, 17)
        events = pd.DataFrame([
            (day, 0, "ST-B", "return", 3),
            (day, 0, "ST-B", "return", 2),
            (day, 9, "ST-NEW", "rent", 4),
            (day, 9, "ST-OLD", "rent", 0),
            (day, 9, "ST-OUT", "rent", 7),
        ], columns=["event_date", "event_hour", "station_id", "event_type", "event_count"])
        audit = compare_training_stations(
            events, {"ST-B", "ST-OLD"}, {"ST-B", "ST-NEW", "ST-OLD", "ST-IDLE"}
        ).set_index("정류소_ID")

        self.assertEqual(audit.index[audit["1.0 포함"] & ~audit["2.0 이용 확인"]].tolist(), ["ST-OLD"])
        self.assertEqual(audit.index[audit["2.0 학습 후보"]].tolist(), ["ST-B", "ST-NEW"])
        self.assertEqual(audit.loc["ST-B", "반납"], 5)
        self.assertFalse(audit.loc["ST-OUT", "2.0 학습 후보"])
        self.assertTrue(audit.loc["ST-OUT", "2.0 이용 확인"])

        selected = set(audit.index[audit["2.0 학습 후보"]])
        panel, report = build_training_frame(
            events, complete_slots(day, 1), selected, day, day,
            return_lookback_days=0, operating_station_ids=selected,
        )
        self.assertEqual(set(panel["정류소_ID"]), selected)
        self.assertEqual((report.row_count, report.rent_total, report.return_total), (48, 4, 5))
        self.assertEqual(report.unverified_station_ids, ())

    def test_audit_with_no_events_keeps_the_master_ids_unobserved(self):
        events = pd.DataFrame(columns=["station_id", "event_type", "event_count"])
        audit = compare_training_stations(events, {"ST-A"}, {"ST-A", "ST-B"})
        self.assertEqual(audit["정류소_ID"].tolist(), ["ST-A", "ST-B"])
        self.assertFalse(audit["2.0 학습 후보"].any())

    def test_cross_boundary_return_and_confirmed_zero_grid(self):
        slots = complete_slots(date(2026, 12, 16), 2)
        events = pd.DataFrame([
            {
                "event_date": date(2026, 12, 17), "event_hour": 0, "station_id": "ST-A",
                "event_type": "return", "event_count": 2,
            },
            {
                "event_date": date(2026, 12, 17), "event_hour": 9, "station_id": "ST-A",
                "event_type": "rent", "event_count": 3,
            },
        ])
        frame, report = build_training_frame(
            events, slots, {"ST-A", "ST-B"}, date(2026, 12, 17), date(2026, 12, 17),
            return_lookback_days=1, operating_station_ids={"ST-A", "ST-B"},
        )
        self.assertEqual(len(frame), 48)
        self.assertEqual(frame["대여"].sum(), 3)
        self.assertEqual(frame["반납"].sum(), 2)
        self.assertEqual(report.row_count, 48)
        zero = frame[(frame["정류소_ID"] == "ST-B") & (frame["기준_시간대"] == 12)].iloc[0]
        self.assertEqual((zero["대여"], zero["반납"]), (0, 0))

    def test_incomplete_source_slot_never_becomes_zero_training_day(self):
        slots = complete_slots(date(2026, 12, 17), 1)
        slots = slots[~((slots["source_date"] == date(2026, 12, 17)) & (slots["source_hour"] == 23))]
        with self.assertRaises(LiveOperationsError):
            build_training_frame(
                pd.DataFrame(), slots, {"ST-A"}, date(2026, 12, 17), date(2026, 12, 17),
                return_lookback_days=0, operating_station_ids={"ST-A"},
            )

    def test_unverified_station_is_not_silently_zero_filled(self):
        slots = complete_slots(date(2026, 12, 17), 1)
        with self.assertRaises(LiveOperationsError):
            build_training_frame(
                pd.DataFrame(), slots, {"ST-A", "ST-B"}, date(2026, 12, 17), date(2026, 12, 17),
                return_lookback_days=0, operating_station_ids={"ST-A"},
            )


if __name__ == "__main__":
    unittest.main()
