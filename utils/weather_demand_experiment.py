"""Compare demand models using historical weather and day-ahead-safe demand lags."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from utils import daily_model_pipeline as daily
from utils.live_training_data import MODEL_COLUMNS


WeatherInterval = Literal[
    "hour_starting_at_observation", "hour_ending_at_observation", "already_aligned",
]
WEATHER_LIMITS = {"기온": (-50, 60), "강수량": (0, 300), "풍속": (0, 100), "습도": (0, 100)}
TARGETS = {"대여": daily.RENTAL_FEATURES, "반납": daily.RETURN_FEATURES}
LAG_HOURS = (24, 168)
LAG_COLUMNS = [f"{target}_lag_{hours}h" for target in TARGETS for hours in LAG_HOURS]
WEATHER_LAG_FEATURES = [*WEATHER_LIMITS, *LAG_COLUMNS]
BASELINE = "기존 RF"
WEATHER = "RF + 기상"
LAGS = "RF + 최근 이용량"
WEATHER_LAGS = "RF + 기상 + 최근 이용량"
MOVING_AVERAGE = "직전 7일 동일 시간대 이동 평균"
MOVING_AVERAGE_COLUMNS = [f"{target}_ma_7d" for target in TARGETS]
EXPERIMENT_MODE = "과거 실측 기상 기반 검증"


@dataclass
class WeatherExperimentResult:
    metrics: pd.DataFrame
    predictions: pd.DataFrame
    daily_totals: pd.DataFrame
    figure: go.Figure


def _weather_hours(
    weather: pd.DataFrame, expected_hours: pd.DatetimeIndex, rainfall_interval: WeatherInterval,
) -> pd.DataFrame:
    if rainfall_interval not in {"hour_starting_at_observation", "hour_ending_at_observation", "already_aligned"}:
        raise ValueError("원천 강수량의 1시간 집계 기준 또는 이미 정렬된 모드를 지정해야 합니다.")
    aligned = rainfall_interval == "already_aligned"
    time_columns = ["기준_날짜", "기준_시간대"] if aligned else ["관측시각"]
    required = [*time_columns, *WEATHER_LIMITS]
    missing = set(required) - set(weather)
    if missing:
        raise ValueError(f"기상 데이터 컬럼 누락: {sorted(missing)}")
    observations = weather[list(WEATHER_LIMITS)].copy()
    if aligned:
        dates = pd.to_datetime(weather["기준_날짜"], format="ISO8601", errors="raise")
        hours = pd.to_numeric(weather["기준_시간대"], errors="raise")
        if (
            dates.dt.tz is not None or not dates.eq(dates.dt.normalize()).all()
            or not (hours.between(0, 23) & hours.mod(1).eq(0)).fillna(False).all()
        ):
            raise ValueError("정렬된 기상 시간 키에는 KST 날짜와 0~23 사이의 정수 시간이 필요합니다.")
        times = dates + pd.to_timedelta(hours, unit="h")
    else:
        times = pd.to_datetime(weather["관측시각"], format="ISO8601", errors="raise")
        if times.dt.tz is not None:
            times = times.dt.tz_convert("Asia/Seoul").dt.tz_localize(None)
    if times.isna().any() or not times.eq(times.dt.floor("h")).all() or times.duplicated().any():
        raise ValueError("기상 관측시각은 결측·중복이 없는 KST 정각이어야 합니다.")
    observations.index = pd.DatetimeIndex(times)

    # An accumulation reported at HH:00 for the hour ending there belongs to HH-1:00.
    rain_offset = pd.Timedelta(hours=int(rainfall_interval == "hour_ending_at_observation"))
    result = pd.DataFrame(index=expected_hours)
    for name, (lower, upper) in WEATHER_LIMITS.items():
        source_hours = expected_hours + rain_offset if name == "강수량" else expected_hours
        raw = observations[name].reindex(source_hours)
        values = pd.to_numeric(raw, errors="coerce")
        invalid = ~values.between(lower, upper).fillna(False)
        if aligned:
            invalid &= raw.notna()
        if invalid.any():
            examples = ", ".join(values.index[invalid].strftime("%Y-%m-%d %H:%M")[:5])
            raise ValueError(
                f"{name} 결측 또는 범위 이탈 {int(invalid.sum())}개 "
                f"(허용 {lower}~{upper}, 원천 관측시각 {examples})"
            )
        result[name] = values.to_numpy(dtype=float)
    return result


def prepare_weather_experiment(
    demand: pd.DataFrame,
    weather: pd.DataFrame,
    *,
    station_ids: set[str],
    rainfall_interval: WeatherInterval,
    train_start: str = "2026-09-19",
    validation_end: str = "2026-12-17",
    include_moving_average: bool = True,
) -> pd.DataFrame:
    """Validate the full panel and align KST hourly weather before fitting any model."""
    expected_hours = pd.date_range(
        pd.Timestamp(train_start).normalize(),
        pd.Timestamp(validation_end).normalize() + pd.Timedelta(hours=23),
        freq="h",
        name="시간대",
    )
    if not station_ids or not len(expected_hours):
        raise ValueError("실험 기간과 학습 대상 정류소 목록을 확인해 주세요.")
    missing = set(MODEL_COLUMNS) - set(demand)
    if missing:
        raise ValueError(f"이용 데이터 컬럼 누락: {sorted(missing)}")
    panel = demand[MODEL_COLUMNS].copy()
    if panel.isna().any().any():
        raise ValueError("이용 데이터에 결측값이 있습니다.")
    dates = pd.to_datetime(panel["기준_날짜"], format="ISO8601", errors="raise")
    if dates.dt.tz is not None or not dates.eq(dates.dt.normalize()).all():
        raise ValueError("이용 데이터 기준_날짜는 KST 날짜여야 합니다.")
    panel["기준_날짜"] = dates
    panel = panel[dates.between(expected_hours[0], expected_hours[-1])].copy()
    for name in ("기준_시간대", *TARGETS):
        values = pd.to_numeric(panel[name], errors="raise")
        if not (values.ge(0) & values.mod(1).eq(0)).all():
            raise ValueError(f"{name}은 0 이상의 정수여야 합니다.")
        panel[name] = values.astype("int64")
    if not panel["기준_시간대"].between(0, 23).all():
        raise ValueError("기준_시간대는 0~23 사이여야 합니다.")
    panel["정류소_ID"] = panel["정류소_ID"].astype("string").str.strip()
    panel["시간대"] = panel["기준_날짜"] + pd.to_timedelta(panel["기준_시간대"], unit="h")
    if (
        set(panel["정류소_ID"]) != station_ids
        or panel.duplicated(["정류소_ID", "시간대"]).any()
        or len(panel) != len(station_ids) * len(expected_hours)
    ):
        raise ValueError("정류소 목록이 다르거나 정류소별 시간대가 누락·중복되었습니다.")

    panel = panel.sort_values(["정류소_ID", "시간대"]).reset_index(drop=True)
    panel["요일"] = panel["기준_날짜"].dt.day_of_week
    station_hourly = panel.groupby("정류소_ID", sort=False)[list(TARGETS)]
    for hours in LAG_HOURS:
        # Dense hourly panels guarantee that shifting by rows equals shifting by hours.
        # The -1 warm-up marker uses no observed values and keeps every training day.
        lags = station_hourly.shift(hours).fillna(-1)
        panel[[f"{target}_lag_{hours}h" for target in TARGETS]] = lags
    if include_moving_average:
        # All seven hours are on previous days at the same station and hour of day.
        panel[MOVING_AVERAGE_COLUMNS] = sum(station_hourly.shift(24 * day) for day in range(1, 8)) / 7

    hourly_weather = _weather_hours(weather, expected_hours, rainfall_interval)
    panel = panel.merge(hourly_weather, left_on="시간대", right_index=True, validate="many_to_one")
    # Apply a common evaluation mask after calculating lags from the complete demand history.
    return panel.dropna(subset=list(WEATHER_LIMITS)).reset_index(drop=True)


def prepare_rf_features(data: pd.DataFrame, target: str, numeric: list[str]) -> pd.DataFrame:
    categorical = TARGETS[target]
    features = daily.prepare_features(data.rename(columns={"정류소_ID": categorical[0]}), categorical)
    return features.join(data[numeric])


def make_experiment_forest(target: str, numeric: list[str]):
    model = daily.make_random_forest_pipeline(TARGETS[target])
    if numeric:
        existing = model.named_steps["preprocessor"].transformers
        model.set_params(preprocessor__transformers=[*existing, ("numeric", "passthrough", numeric)])
    return model


def _fit_predict(
    train: pd.DataFrame, valid: pd.DataFrame, target: str, numeric: list[str],
) -> np.ndarray:
    train_features = prepare_rf_features(train, target, numeric)
    valid_features = prepare_rf_features(valid, target, numeric)
    model = make_experiment_forest(target, numeric)
    model.fit(train_features, train[target].astype(float))
    return model.predict(valid_features)


def _daily_figure(totals: pd.DataFrame) -> go.Figure:
    figure = make_subplots(rows=2, cols=1, shared_xaxes=True, subplot_titles=list(TARGETS))
    colors = {
        "실제": "#222222", BASELINE: "#4169A8", WEATHER: "#138570", LAGS: "#7655A3",
        WEATHER_LAGS: "#A34B11", MOVING_AVERAGE: "#676767",
    }
    for row, target in enumerate(TARGETS, start=1):
        subset = totals[totals["대상"].eq(target)]
        for name, color in colors.items():
            values = subset[subset["시리즈"].eq(name)]
            figure.add_trace(
                go.Scatter(
                    x=values["기준_날짜"], y=values["이용량"], name=name,
                    legendgroup=name, showlegend=row == 1, mode="lines+markers",
                    line={"color": color, "dash": "solid" if name == "실제" else "dash"},
                ),
                row=row, col=1,
            )
        figure.update_yaxes(title_text="건", row=row, col=1)
    figure.update_layout(title=f"날짜별 실제·예측 이용량 · {EXPERIMENT_MODE}", height=620)
    figure.update_xaxes(title_text="날짜 (KST)", row=2, col=1)
    return figure


def run_weather_experiment(
    demand: pd.DataFrame,
    weather: pd.DataFrame,
    *,
    station_ids: set[str],
    rainfall_interval: WeatherInterval,
    train_start: str = "2026-09-19",
    validation_start: str = "2026-12-04",
    validation_end: str = "2026-12-17",
    expected_experiment_rows: int | None = None,
) -> WeatherExperimentResult:
    """Evaluate fixed RFs using observed weather and rolling prior-day usage.

    The 24h/168h values may use actuals from earlier validation days. The models
    are fitted once before validation; no validation day contributes fit targets.
    """
    cutoff = pd.Timestamp(validation_start).normalize()
    if not pd.Timestamp(train_start).normalize() < cutoff <= pd.Timestamp(validation_end).normalize():
        raise ValueError("검증 시작일은 학습 시작일 이후이며 검증 종료일 이하여야 합니다.")
    panel = prepare_weather_experiment(
        demand, weather, station_ids=station_ids, rainfall_interval=rainfall_interval,
        train_start=train_start, validation_end=validation_end,
    )
    train = panel[panel["기준_날짜"].lt(cutoff)]
    valid = panel[panel["기준_날짜"].ge(cutoff)]
    if expected_experiment_rows is not None and len(panel) != expected_experiment_rows:
        raise ValueError(f"공통 실험 행 수가 예상과 다릅니다. 실제 {len(panel):,}, 예상 {expected_experiment_rows:,}")
    if train.empty or valid.empty:
        raise ValueError("공통 기상 조건을 충족하는 학습 또는 검증 행이 없습니다.")
    if valid[MOVING_AVERAGE_COLUMNS].isna().any().any():
        raise ValueError("모든 검증 행에 대해 직전 7일 이용 이력이 필요합니다.")
    weather_columns = list(WEATHER_LIMITS)
    specs = {
        BASELINE: [], WEATHER: weather_columns, LAGS: LAG_COLUMNS,
        WEATHER_LAGS: WEATHER_LAG_FEATURES, MOVING_AVERAGE: None,
    }
    scores = []
    predictions = []
    for target in TARGETS:
        actual = valid[target].to_numpy()
        detail = valid[MODEL_COLUMNS[:3]].assign(대상=target, 실제=actual)
        for name, numeric in specs.items():
            predicted = (
                valid[f"{target}_ma_7d"].to_numpy()
                if numeric is None else _fit_predict(train, valid, target, numeric)
            )
            detail[name] = predicted
            scores.append({
                "대상": target, "모델": name, "검증방식": EXPERIMENT_MODE,
                "사용 기상": "과거 실측" if name in {WEATHER, WEATHER_LAGS} else "미사용",
                "MAE": mean_absolute_error(actual, predicted),
                "RMSE": np.sqrt(mean_squared_error(actual, predicted)),
                "R²": r2_score(actual, predicted, force_finite=False) if np.ptp(actual) else np.nan,
                "평균 편향(예측−실제)": float((predicted - actual).mean()),
                "학습 행 수": 0 if numeric is None else len(train), "검증 행 수": len(valid),
            })
        predictions.append(detail)
    hourly = pd.concat(predictions, ignore_index=True)
    totals = hourly.groupby(["기준_날짜", "대상"], as_index=False)[["실제", *specs]].sum().melt(
        id_vars=["기준_날짜", "대상"], var_name="시리즈", value_name="이용량",
    )
    return WeatherExperimentResult(pd.DataFrame(scores), hourly, totals, _daily_figure(totals))
