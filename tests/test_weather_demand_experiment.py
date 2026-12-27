import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from utils import daily_model_pipeline as daily
from utils import weather_demand_experiment as experiment


class WeatherDemandExperimentTests(unittest.TestCase):
    def setUp(self):
        self.start = "2026-09-19"
        self.end = "2026-09-28"
        self.stations = {"ST-A", "ST-B"}
        self.hours = pd.date_range(self.start, periods=10 * 24, freq="h")
        self.demand = pd.MultiIndex.from_product(
            [self.hours, sorted(self.stations)], names=["시간대", "정류소_ID"],
        ).to_frame(index=False)
        self.demand["기준_날짜"] = self.demand["시간대"].dt.normalize()
        self.demand["기준_시간대"] = self.demand["시간대"].dt.hour
        self.demand["대여"] = np.arange(len(self.demand)) % 13
        self.demand["반납"] = np.arange(len(self.demand)) % 17
        weather_times = pd.date_range(self.start, periods=len(self.hours) + 1, freq="h")
        self.weather = pd.DataFrame({
            "관측시각": weather_times.strftime("%Y-%m-%d %H:%M:%S"),
            "기온": 21.0, "강수량": 0.0, "풍속": 1.7, "습도": 55.0,
        })
        self.weather.loc[0, "관측시각"] = self.start  # CSV stores midnight as a date.
        self.kwargs = {
            "station_ids": self.stations, "rainfall_interval": "hour_ending_at_observation",
            "train_start": self.start, "validation_end": self.end,
        }

    def test_rainfall_moves_one_hour_only_for_ending_labels(self):
        self.weather.loc[1, "강수량"] = 6.0
        ended = experiment.prepare_weather_experiment(self.demand, self.weather, **self.kwargs)
        starting = experiment.prepare_weather_experiment(
            self.demand, self.weather,
            **{**self.kwargs, "rainfall_interval": "hour_starting_at_observation"},
        )
        self.assertEqual(ended.loc[ended["강수량"].eq(6), "시간대"].unique().tolist(), [self.hours[0]])
        self.assertEqual(starting.loc[starting["강수량"].eq(6), "시간대"].unique().tolist(), [self.hours[1]])
        with self.assertRaisesRegex(ValueError, "강수량 결측"):
            experiment.prepare_weather_experiment(self.demand, self.weather.iloc[:-1], **self.kwargs)

    def test_rejects_missing_invalid_and_duplicate_observations(self):
        for name, value in [("기온", None), ("강수량", -1), ("풍속", np.inf), ("습도", 110)]:
            with self.subTest(name=name):
                weather = self.weather.copy()
                weather.loc[1, name] = value
                with self.assertRaisesRegex(ValueError, name):
                    experiment.prepare_weather_experiment(self.demand, weather, **self.kwargs)
        duplicate = pd.concat([self.weather, self.weather.iloc[[0]]], ignore_index=True)
        with self.assertRaisesRegex(ValueError, "중복"):
            experiment.prepare_weather_experiment(self.demand, duplicate, **self.kwargs)
        with self.assertRaisesRegex(ValueError, "누락·중복"):
            experiment.prepare_weather_experiment(self.demand.iloc[1:], self.weather, **self.kwargs)

    def test_lags_ignore_current_and_future_truth_and_preserve_initial_days(self):
        cutoff = pd.Timestamp("2026-09-27")
        left = experiment.prepare_weather_experiment(self.demand, self.weather, **self.kwargs)
        updated = self.demand.copy()
        updated.loc[updated["시간대"].ge(cutoff), ["대여", "반납"]] = 999
        right = experiment.prepare_weather_experiment(updated, self.weather, **self.kwargs)
        mask = left["시간대"].lt(cutoff + pd.Timedelta(days=1))
        features = experiment.LAG_COLUMNS + experiment.MOVING_AVERAGE_COLUMNS
        pd.testing.assert_frame_equal(left.loc[mask, features], right.loc[mask, features])
        first = left[left["정류소_ID"].eq("ST-A")].reset_index(drop=True)
        self.assertEqual(first.loc[0, "대여_lag_168h"], -1)
        self.assertEqual(first.loc[24, "반납_lag_24h"], first.loc[0, "반납"])
        self.assertEqual(first.loc[168, "대여_lag_168h"], first.loc[0, "대여"])

    def test_aligned_weather_keeps_rain_labels_and_usage_history_across_weather_gaps(self):
        weather = self.weather.iloc[:-1].copy()
        weather["기준_날짜"] = self.hours.normalize()
        weather["기준_시간대"] = self.hours.hour
        weather = weather.drop(columns="관측시각")
        day = pd.Timestamp("2026-09-27 09:00")
        previous = day - pd.Timedelta(days=1)
        weather.loc[self.hours == previous, "기온"] = np.nan
        weather.loc[self.hours == day, "강수량"] = 6.0
        panel = experiment.prepare_weather_experiment(
            self.demand, weather, **{**self.kwargs, "rainfall_interval": "already_aligned"},
        )
        self.assertFalse(panel["시간대"].eq(previous).any())
        self.assertEqual(panel.loc[panel["강수량"].eq(6), "시간대"].unique().tolist(), [day])
        source = self.demand[self.demand["정류소_ID"].eq("ST-A")].set_index("시간대")["대여"]
        row = panel[panel["정류소_ID"].eq("ST-A") & panel["시간대"].eq(day)].iloc[0]
        self.assertEqual(row["대여_lag_24h"], source.loc[previous])
        self.assertAlmostEqual(
            row["대여_ma_7d"], source.loc[[day - pd.Timedelta(days=i) for i in range(1, 8)]].mean(),
        )

    def test_five_models_use_same_weather_complete_validation_rows(self):
        cutoff = "2026-09-27"
        starts = []
        weather = self.weather.iloc[:-1].assign(
            기준_날짜=self.hours.normalize(), 기준_시간대=self.hours.hour,
        ).drop(columns="관측시각")
        weather.loc[weather.index[-1], "습도"] = np.nan

        def capture(train, valid, target, numeric):
            starts.append((train["기준_날짜"].max(), valid["기준_날짜"].min()))
            return original(train, valid, target, numeric)

        original = experiment._fit_predict
        with (
            patch.dict(daily.RF_PARAMS, {"n_estimators": 2, "n_jobs": 1}),
            patch.object(experiment, "_fit_predict", side_effect=capture),
        ):
            result = experiment.run_weather_experiment(
                self.demand, weather, validation_start=cutoff,
                expected_experiment_rows=(10 * 24 - 1) * 2,
                **{**self.kwargs, "rainfall_interval": "already_aligned"},
            )
        self.assertEqual(starts, [(pd.Timestamp("2026-09-26"), pd.Timestamp(cutoff))] * 8)
        self.assertEqual(len(result.metrics), 10)
        self.assertEqual(set(result.metrics["학습 행 수"]), {0, 8 * 24 * 2})
        self.assertEqual(set(result.metrics["검증 행 수"]), {(2 * 24 - 1) * 2})
        self.assertEqual(len(result.figure.data), 12)
        self.assertEqual(len(result.daily_totals), 2 * 2 * 6)
        for score in result.metrics.to_dict("records"):
            rows = result.predictions[result.predictions["대상"].eq(score["대상"])]
            residual = rows[score["모델"]] - rows["실제"]
            self.assertAlmostEqual(score["평균 편향(예측−실제)"], residual.mean())
            self.assertAlmostEqual(score["MAE"], residual.abs().mean())
