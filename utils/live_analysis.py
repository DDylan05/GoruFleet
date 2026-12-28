"""Shared read-only operating analysis for the four live pages."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import Lock
from time import monotonic

import pandas as pd

from utils import demand_predictor
from utils.live_dashboard_data import day_inventory, load_day_files, read_dashboard_weather, read_dashboard_window
from utils.live_data_probe import KST, load_gangseo_ids
from utils.live_inventory import (
    WAITING_FOR_FORECAST, WAITING_FOR_STOCK, available_response_hours, forecast_operating_day,
    has_contiguous_stock_forecast, simulate_live_response,
)
from utils.live_operations import LiveOperationsError, check_operations_database, load_neon_database_url
from utils.live_refresh import Publication, read_publication, read_published_inputs, refresh_root
from utils.relocation_planner import load_station_master

REFRESH_SECONDS = 300
STOCK_DELAY = timedelta(minutes=90)
LIVE_ANALYSIS_SCHEMA_VERSION = 7
LIVE_STAGES = (1, 2, 3)
STATION_NAMES_PATH = demand_predictor.BASE_DIR / "data" / "gangseo_station_names.csv"


class OperationsDatabaseMismatch(LiveOperationsError):
    """An active publication came from a different Neon database."""


@dataclass(frozen=True)
class LiveAnalysis:
    day: pd.Timestamp
    reference_at: pd.Timestamp | None
    prepared_at: datetime
    observed_at: pd.Timestamp | None
    usage_at: pd.Timestamp | None
    forecast_file_at: datetime | None
    prediction: pd.DataFrame
    forecast_weather: pd.DataFrame
    observed_weather: pd.DataFrame
    events: pd.DataFrame
    source_slots: pd.DataFrame
    latest_stock: pd.DataFrame
    projection: pd.DataFrame
    stations: pd.DataFrame
    responses: dict[int, dict]
    issue: str | None
    notes: tuple[str, ...] = ()
    publication: Publication | None = None
    stock_history: pd.DataFrame | None = None
    inventory_history: pd.DataFrame | None = None
    opening_stock: pd.DataFrame | None = None
    demand_cutoff: pd.Timestamp | None = None

    @property
    def reference_rows(self) -> pd.DataFrame:
        if self.reference_at is None:
            return self.projection.iloc[:0]
        return self.projection.loc[self.projection["기준_시간대"].eq(self.reference_at.hour)]


@dataclass(frozen=True)
class LiveAnalysisView:
    analysis: LiveAnalysis | None
    last_attempt: datetime
    message: str | None


def _read_forecast_weather(path, now) -> pd.DataFrame:
    audit_path = path.with_name(f"{path.stem}_audit.csv")
    if not audit_path.is_file():
        return pd.DataFrame()
    columns = ["target_at", "as_of", "weather_issued_at", "weather_received_at", "기온", "강수량"]
    data = pd.read_csv(audit_path, usecols=lambda field: field in (*columns, "습도", "풍속"), encoding="utf-8-sig")
    for name in columns[:4]:
        data[name] = pd.to_datetime(data[name], format="mixed", utc=True, errors="coerce").dt.tz_convert("Asia/Seoul")
    return data.loc[data["as_of"].le(now) & data["weather_received_at"].le(now) & data["weather_issued_at"].le(now)]


def load_operating_stations() -> pd.DataFrame:
    targets = load_gangseo_ids()
    stations = load_station_master().loc[lambda frame: frame["대여소_ID"].isin(targets)].copy()
    if STATION_NAMES_PATH.is_file():
        names = pd.read_csv(STATION_NAMES_PATH, encoding="utf-8-sig", dtype="string").set_index("대여소_ID")["대여소명"]
        stored = stations["대여소명"].astype("string").str.strip()
        has_name = stored.notna() & stored.ne("") & stored.ne(stations["대여소_ID"])
        stations["대여소명"] = stored.where(has_name, stations["대여소_ID"].map(names)).fillna(stations["대여소_ID"])
    return stations


def load_live_analysis(now: datetime, *, publication: Publication | None = None) -> LiveAnalysis:
    """Assemble the latest Neon data and saved candidate forecast without running a model."""
    if publication is None:
        publication = read_publication()
        if publication is not None and publication.database_target is not None:
            target = check_operations_database(load_neon_database_url())["database_target"]
            if target != publication.database_target:
                raise OperationsDatabaseMismatch("Streamlit 연결과 로컬 예측 결과의 Neon 운영 대상이 다릅니다.")
    cutoff = now if publication is None else publication.cutoff
    today = cutoff.astimezone(KST).date()
    window_start = today - timedelta(days=6)
    if publication is None:
        database_url = load_neon_database_url()
        window = read_dashboard_window(database_url, window_start, today)
    else:
        window, weather = read_published_inputs(publication)
    stock_cutoff = cutoff if publication is None else min(cutoff, publication.stock_at)
    stock = window["stock"].loc[window["stock"]["observed_at"].le(stock_cutoff)]
    recent_stock = stock.loc[stock["observed_at"].dt.date.ge(window_start)]
    day = pd.Timestamp(today if recent_stock.empty else recent_stock["observed_at"].max().date())
    slots = window["slots"].loc[window["slots"]["day"].eq(day.date())]
    events = window["events"].loc[window["events"]["day"].eq(day.date())]
    usage_at = pd.concat([slots["updated_at"], events["updated_at"]], ignore_index=True).max()
    path = (demand_predictor.WEATHER_PREDICTION_DIR / f"demand_forecast_{day:%Y%m%d}.csv"
            if publication is None else publication.forecast_path)
    prediction, bounds, file_history, notes = load_day_files(day, prediction_path=path, use_saved_bounds=False)
    try:
        forecast_file_at = datetime.fromtimestamp(path.stat().st_mtime, tz=KST)
    except OSError:
        forecast_file_at = None
    latest, observed_at, midnight, history = day_inventory(stock, day, file_history, window.get("stock_history"))
    if publication is not None:
        evidence = publication.folder / "stock_history_notes.json"
        if evidence.is_file():
            notes.extend(json.loads(evidence.read_text(encoding="utf-8")))
    projection, _, _ = forecast_operating_day(prediction, latest, observed_at, midnight, history, bounds, day)

    stations = load_operating_stations()
    reference = None if pd.isna(observed_at) else observed_at.floor("h")
    confirmed = set(latest["station_id"])
    issue = None
    responses = {}
    if latest.empty:
        issue = "최근 7일에 재고 스냅샷이 없습니다."
    elif prediction.empty:
        issue = "최신 재고 관측일의 후보 예측 CSV를 확인하지 못했습니다."
    elif (publication is not None and (observed_at != publication.stock_at or
          reference != pd.Timestamp(cutoff).floor("h"))):
        issue = WAITING_FOR_FORECAST
    elif projection.empty or not has_contiguous_stock_forecast(prediction, latest, observed_at):
        issue = WAITING_FOR_FORECAST
    elif reference.hour in available_response_hours(projection, stations, confirmed):
        responses = {stage: simulate_live_response(projection, stations, day, stage, reference.hour,
                                                   confirmed_station_ids=confirmed) for stage in LIVE_STAGES}
    else:
        notes.append("기준 시간대에 적정 재고 범위와 정류소 좌표를 확인한 대응 후보가 없습니다.")
    if issue is not None:
        projection = projection.iloc[:0]

    if publication is None:
        try:
            weather = read_dashboard_weather(database_url, day.date(), cutoff)
        except Exception:
            weather = pd.DataFrame()
            notes.append("기상 실측 갱신에 실패했습니다.")
    try:
        forecast_weather = _read_forecast_weather(path, cutoff)
    except (OSError, ValueError):
        forecast_weather = pd.DataFrame()
        notes.append("후보 예측의 기상 입력 기록을 읽지 못했습니다.")
    prepared_at = now if publication is None else (publication.published_at or publication.cutoff)
    demand_cutoff = cutoff
    if publication and publication.folder.name.startswith("stock-"):
        audit = pd.read_csv(path.with_name(path.stem + "_audit.csv"), usecols=["기준_시간대", "as_of"])
        demand_cutoff = pd.to_datetime(audit.loc[audit["기준_시간대"].eq(reference.hour), "as_of"], utc=True).max()
        if pd.isna(demand_cutoff) or demand_cutoff > cutoff:
            raise ValueError("재사용한 수요 예측의 입력 시각을 확인할 수 없습니다.")
    return LiveAnalysis(day, reference, prepared_at, observed_at, usage_at, forecast_file_at, prediction, forecast_weather, weather, events,
                        slots, latest, projection, stations, responses, issue, tuple(notes), publication, stock, history, midnight,
                        demand_cutoff)


class LiveAnalysisStore:
    """Reuse one analysis per refresh interval and retain the last successful result."""

    def __init__(self):
        self._lock = Lock()
        self._last_attempt_tick = None
        self._last_good = None
        self._view = None
        self._publication_stamp = None

    def get(self, now: datetime, *, force: bool = False) -> LiveAnalysisView:
        with self._lock:
            tick = monotonic()
            current_hour = pd.Timestamp(now).tz_convert(KST).floor("h")
            try:
                stamp = (refresh_root() / "active.json").stat().st_mtime_ns
            except OSError:
                stamp = None
            if (not force and self._last_attempt_tick is not None
                    and pd.Timestamp(self._view.last_attempt).tz_convert(KST).floor("h") == current_hour
                    and tick - self._last_attempt_tick < REFRESH_SECONDS and stamp == self._publication_stamp):
                return self._view
            self._last_attempt_tick = tick
            self._publication_stamp = stamp
            try:
                analysis = load_live_analysis(now)
            except OperationsDatabaseMismatch as exc:
                self._last_good = None
                self._view = LiveAnalysisView(None, now, str(exc))
            except LiveOperationsError:
                self._view = LiveAnalysisView(self._last_good, now, ".streamlit/secrets.toml의 Neon_key 또는 NEON_DATABASE_URL을 확인해 주세요.")
            except Exception:
                self._view = LiveAnalysisView(self._last_good, now, "최신 운영 데이터를 읽거나 계산하지 못했습니다.")
            else:
                if ("기상 실측 갱신에 실패했습니다." in analysis.notes and self._last_good is not None
                        and self._last_good.day == analysis.day):
                    analysis = replace(analysis, observed_weather=self._last_good.observed_weather)
                message = analysis.issue
                if analysis.issue is None:
                    reference = getattr(analysis, "reference_at", None)
                    if reference is not None and reference < current_hour:
                        message = WAITING_FOR_STOCK
                    previous_at = getattr(self._last_good, "observed_at", None)
                    fresh_stock = previous_at is None or reference is None or analysis.observed_at > previous_at
                    upgraded = (previous_at is not None and previous_at == analysis.observed_at and getattr(self._last_good, "publication", None)
                                and self._last_good.publication.folder.name.startswith("stock-")
                                and analysis.publication and analysis.publication.folder.name.startswith("run-"))
                    if self._last_good is None or (message is None and (fresh_stock or upgraded)):
                        self._last_good = analysis
                self._view = LiveAnalysisView(self._last_good or analysis, now, message)
            return self._view
