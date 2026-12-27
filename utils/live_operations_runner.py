"""Run the candidate forecast through the dashboard's live operating policy."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from utils.demand_predictor import WEATHER_PREDICTION_DIR
from utils.live_dashboard_data import day_inventory, load_day_files, read_dashboard_window
from utils.live_data_probe import KST
from utils.live_inventory import (
    WAITING_FOR_FORECAST, WAITING_FOR_STOCK, available_response_hours, forecast_operating_day,
    has_contiguous_stock_forecast, simulate_live_response,
)
from utils.live_operations import load_neon_database_url
from utils.live_stock_history import empty_stock_history, supplement_stock_history
from utils.relocation_planner import load_station_master


@dataclass(frozen=True)
class LiveOperationsRun:
    prediction_path: Path
    observed_at: pd.Timestamp
    latest_stock: pd.DataFrame
    unconfirmed_station_ids: tuple[str, ...]
    projection: pd.DataFrame
    bounds_basis: str
    available_hours: list[int]
    response_hour: int | None
    response: dict | None
    messages: list[str]


class LiveOperationsPending(RuntimeError):
    """No connected stock/forecast is available for the requested view yet."""


_last_live_runs: dict[tuple[bytes, int, int | None], LiveOperationsRun] = {}


def _hold_latest(key, now, notice: str, *, historical: bool) -> LiveOperationsRun:
    if historical:
        raise LiveOperationsPending(notice)
    from utils.live_analysis import OperationsDatabaseMismatch, load_live_analysis
    from utils.live_refresh import read_publication

    previous = _last_live_runs.get(key)
    published = read_publication()
    if published is not None and (previous is None or published.stock_at > previous.observed_at):
        try:
            analysis = load_live_analysis(now)
        except OperationsDatabaseMismatch:
            if previous is None:
                raise
        else:
            _, stage, hour = key
            if analysis.publication is not None and analysis.issue is None and (
                hour is None or hour == analysis.reference_at.hour
            ):
                confirmed = set(analysis.latest_stock["station_id"])
                hours = available_response_hours(analysis.projection, analysis.stations, confirmed)
                response = analysis.responses.get(stage)
                return LiveOperationsRun(
                    analysis.publication.forecast_path, analysis.observed_at, analysis.latest_stock,
                    tuple(sorted(set(analysis.prediction["대여소_ID"]) - confirmed)), analysis.projection,
                    "마지막 정상 분석의 적정 재고 범위", hours,
                    analysis.reference_at.hour if response is not None else None, response, [*analysis.notes, notice],
                )
    if previous is not None:
        return replace(previous, messages=[*previous.messages, notice])
    raise LiveOperationsPending(notice)


def run_candidate_live_operations(
    *, target_date: str | None = None, prediction_path: str | Path | None = None,
    stage: int = 3, hour: int | None = None, backfill_stock_history: bool = True,
) -> LiveOperationsRun:
    """Use the new candidate or its existing CSV and the latest Neon snapshot for the day."""
    now = datetime.now(KST)
    today = now.date()
    day = pd.Timestamp(target_date or today)
    if pd.isna(day) or day.tzinfo is not None or day.date() > today:
        raise ValueError("재고가 있는 오늘 또는 이전의 KST 날짜를 지정하세요.")
    day = day.normalize()
    if prediction_path is None and day.date() != today:
        raise ValueError("과거 운영일에는 해당 날짜에 생성한 prediction_path를 지정하세요.")
    if stage not in (1, 2, 3) or (hour is not None and hour not in range(24)):
        raise ValueError("프로모션 단계는 1~3, 대응 시간대는 0~23이어야 합니다.")

    database_url = load_neon_database_url()
    key = (sha256(database_url.encode()).digest(), stage, hour)
    historical = day.date() != today
    current_hour = pd.Timestamp(now).floor("h")
    data = read_dashboard_window(database_url, day.date(), day.date())
    stock = data["stock"].loc[data["stock"]["observed_at"].le(now)]
    current = stock.loc[stock["observed_at"].dt.date.eq(day.date()), "observed_at"].max()
    if pd.isna(current) or (not historical and current < current_hour):
        return _hold_latest(key, now, WAITING_FOR_STOCK, historical=historical)

    infer = prediction_path is None
    if infer:
        WEATHER_PREDICTION_DIR.mkdir(parents=True, exist_ok=True)
    staging = TemporaryDirectory(prefix=".live-run-", dir=WEATHER_PREDICTION_DIR) if infer else nullcontext()
    with staging as folder:
        if infer:
            from utils.weather_demand_predictor import run_weather_candidate_prediction

            try:
                result = run_weather_candidate_prediction(day.date().isoformat(), database_url=database_url, output_dir=folder)
            except ValueError:
                if pd.Timestamp(datetime.now(KST)).floor("h") != current_hour:
                    return _hold_latest(key, now, WAITING_FOR_STOCK, historical=False)
                raise
            if pd.Timestamp(result.as_of).floor("h") != current_hour:
                return _hold_latest(key, now, WAITING_FOR_STOCK, historical=False)
            prediction_path = result.forecast_path
        try:
            computed = _run_connected_forecast(day, Path(prediction_path), data, stock, current, now,
                                                database_url, stage, hour, backfill_stock_history)
        except LiveOperationsPending as exc:
            return _hold_latest(key, now, str(exc), historical=historical)
        if not historical and pd.Timestamp(datetime.now(KST)).floor("h") != current_hour:
            return _hold_latest(key, now, WAITING_FOR_STOCK, historical=False)
        if infer:
            source = computed.prediction_path
            for suffix in ("_audit.csv", "_profile.csv", ".csv"):
                artifact = source.with_name(source.stem + suffix)
                if artifact.is_file():
                    artifact.replace(WEATHER_PREDICTION_DIR / artifact.name)
            computed = replace(computed, prediction_path=WEATHER_PREDICTION_DIR / source.name)
    if not historical:
        _last_live_runs[key] = computed
    return computed


def _run_connected_forecast(day, prediction_path, data, stock, current, now, database_url, stage, hour,
                            backfill_stock_history) -> LiveOperationsRun:
    prediction, bounds, file_history, messages = load_day_files(
        day, prediction_path=prediction_path, use_saved_bounds=False,
    )
    latest = stock.loc[stock["observed_at"].eq(current)]
    if not has_contiguous_stock_forecast(prediction, latest, current):
        raise LiveOperationsPending(WAITING_FOR_FORECAST)
    archive = data.get("stock_history", empty_stock_history())
    if backfill_stock_history:
        archive, notes = supplement_stock_history(database_url, stock, archive, prediction, current, now=now)
        messages.extend(notes)
    latest, observed_at, midnight, history = day_inventory(stock, day, file_history, archive)
    projection, _, bounds_basis = forecast_operating_day(
        prediction, latest, observed_at, midnight, history, bounds, day,
    )
    if projection.empty:
        raise LiveOperationsPending(WAITING_FOR_FORECAST)
    targets = set(prediction["대여소_ID"])
    confirmed = set(latest["station_id"])
    missing = tuple(sorted(targets - confirmed))
    response, response_hour, hours = None, None, []
    stations = load_station_master()
    hours = available_response_hours(projection, stations, confirmed)
    if not hours:
        messages.append("최근 7일의 적정 재고 범위와 정류소 좌표가 확인된 대응 시간대가 없습니다.")
    else:
        response_hour = hours[0] if hour is None else hour
        if response_hour not in hours:
            raise ValueError(f"{response_hour:02d}시 대응안은 계산할 수 없습니다. 가능 시간대: {hours}")
        response = simulate_live_response(
            projection, stations, day, stage, response_hour, confirmed_station_ids=confirmed,
        )
    return LiveOperationsRun(
        prediction_path, observed_at, latest, missing, projection, bounds_basis,
        hours, response_hour, response, messages,
    )
