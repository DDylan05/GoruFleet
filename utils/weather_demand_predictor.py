"""Opt-in day forecast using the fitted weather and recent-usage candidate."""
from __future__ import annotations

import gc
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import joblib
import numpy as np
import pandas as pd
import psutil
import sklearn
from psycopg import Error as DatabaseError

from utils import demand_predictor as demand
from utils.daily_model_pipeline import get_latest_model_paths, prepare_features
from utils.kma_weather import HOUR, KST, WeatherError, fetch_forecast, latest_forecast_issue, load_kma_api_key
from utils.live_operations import LiveOperationsError, load_neon_database_url
from utils.project_secrets import load_secret
from utils.weather_demand_experiment import LAG_HOURS, TARGETS, WEATHER_LAG_FEATURES, WEATHER_LIMITS, prepare_rf_features
from utils.weather_model_training import MODEL_NAMES, _read_json, _sha256
from utils.weather_prediction_inputs import (
    ForecastInput, read_recent_usage, read_stored_forecasts, select_forecasts, usage_features,
)

CANDIDATE_PATH = demand.BASE_DIR / "models/weather_lags_candidate/rf-weather-lags-20261217"
STATION_PATH = demand.BASE_DIR / "outputs/station_ids_v2.csv"


@dataclass(frozen=True)
class WeatherPredictionResult:
    forecast: pd.DataFrame
    audit: pd.DataFrame
    profile: pd.DataFrame
    forecast_path: Path
    as_of: datetime


def _check_model_timestamp(value: str | None, cutoff: datetime, label: str) -> None:
    if value:
        timestamp = pd.Timestamp(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize(KST)
        if timestamp > cutoff:
            raise ValueError(f"{label} 모델은 예측 기준 시각 이후에 생성되었습니다.")


class Candidate:
    """Resolve and verify a trusted, locally produced training bundle."""

    def __init__(self, directory: str | Path, station_csv: str | Path):
        self.directory = Path(directory)
        self.manifest = _read_json(self.directory / "manifest.json")
        settings_path = self.directory / "training_settings.json"
        self.settings_hash = self.manifest["settings"]["sha256"]
        if self.manifest["settings"]["path"] != settings_path.name or _sha256(settings_path) != self.settings_hash:
            raise ValueError("후보 모델 학습 설정이 완료 기록과 일치하지 않습니다.")
        self.settings = _read_json(settings_path)
        if (
            self.manifest["version"] != self.settings["version"]
            or self.settings["numeric_features"] != WEATHER_LAG_FEATURES
            or self.settings["categorical_features"] != TARGETS
            or self.settings["lag_hours"] != list(LAG_HOURS)
            or self.settings["rainfall_interval"] != "already_aligned"
            or self.settings["lag_missing_value"] != -1
        ):
            raise ValueError("후보 모델의 학습 입력 정의를 확인해 주세요.")
        if self.settings["library_versions"]["scikit_learn"] != sklearn.__version__:
            raise ValueError("후보 모델을 학습할 때 사용한 scikit-learn 버전의 커널이 필요합니다.")
        station_path = Path(station_csv)
        if _sha256(station_path) != self.settings["inputs"]["stations"]["sha256"]:
            raise ValueError("정류소 목록 파일이 후보 모델 학습 당시 파일과 다릅니다.")
        station = pd.read_csv(station_path, dtype={"station_id": "string"})["station_id"].str.strip()
        if station.isna().any() or station.eq("").any() or station.duplicated().any() or len(station) != self.settings["station_count"]:
            raise ValueError("후보 모델의 학습 대상 정류소 목록이 올바르지 않습니다.")
        self.stations = set(station)

    def model_file(self, target: str, *, as_of: datetime | None = None) -> tuple[Path, str]:
        name = MODEL_NAMES[target]
        entry = self.manifest["models"][name]
        if entry["path"] != f"{name}/{name}_rf.joblib" or entry["metadata"] != f"{name}/metadata.json":
            raise ValueError(f"{target} 모델 파일 경로가 예상과 다릅니다.")
        metadata = self.directory / entry["metadata"]
        if _sha256(metadata) != entry["metadata_sha256"]:
            raise ValueError(f"{target} 후보 모델의 저장 기록이 일치하지 않습니다.")
        record = _read_json(metadata)
        if (
            record["target"] != target or record["settings_sha256"] != self.settings_hash
            or record["sha256"] != entry["sha256"] or record["features"] != [*TARGETS[target], *WEATHER_LAG_FEATURES]
        ):
            raise ValueError(f"{target} 후보 모델의 학습 설정이 일치하지 않습니다.")
        if as_of is not None:
            _check_model_timestamp(record["completed_at"], as_of, target)
        return self.directory / entry["path"], entry["sha256"]


def _model_predict(path: Path, target: str, features: pd.DataFrame | None, station_ids: set[str], *,
                   checksum: str | None = None, expected_trees: int | None = None) -> tuple[np.ndarray | None, dict]:
    hash_start = perf_counter()
    if checksum is not None and _sha256(path) != checksum:
        raise ValueError(f"{target} 모델 파일이 저장 기록과 일치하지 않습니다: {path}")
    hash_seconds = perf_counter() - hash_start if checksum else 0.0
    process = psutil.Process()
    before = process.memory_info().rss
    print(f"[{target}] 모델 로딩 · {path.name}", flush=True)
    started = perf_counter()
    model = joblib.load(path)
    load_seconds = perf_counter() - started
    loaded = process.memory_info().rss
    predicted = None
    predict_seconds = 0.0
    try:
        learned = demand._extract_station_categories(model, TARGETS[target][0])
        tree_count = len(model.named_steps["model"].estimators_)
        if expected_trees is not None and (tree_count != expected_trees or learned != station_ids):
            raise ValueError(f"{target} 모델의 트리 수 또는 학습 정류소가 저장 기록과 다릅니다.")
        if station_ids - learned:
            raise ValueError(f"{target} 모델에 미학습 정류소가 있습니다: {sorted(station_ids - learned)[:10]}")
        if features is not None:
            if list(model.feature_names_in_) != list(features.columns):
                raise ValueError(f"{target} 모델의 입력 스키마가 일치하지 않습니다.")
            started = perf_counter()
            predicted = model.predict(features)
            predict_seconds = perf_counter() - started
            if predicted.shape != (len(features),) or not np.isfinite(predicted).all():
                raise ValueError(f"{target} 예측 결과에 결측·무한대 또는 행 수 오류가 있습니다.")
    finally:
        del model
        gc.collect()
    after = process.memory_info()
    profile = {
        "target": target, "file": path.name, "file_bytes": path.stat().st_size, "trees": tree_count,
        "checksum_seconds": hash_seconds, "load_seconds": load_seconds, "predict_seconds": predict_seconds,
        "rss_before_bytes": before, "rss_loaded_bytes": loaded, "rss_delta_bytes": loaded - before,
        "rss_released_bytes": after.rss, "process_peak_rss_bytes": getattr(after, "peak_wset", None),
    }
    return predicted, profile


def benchmark_candidate_models(model_dir: str | Path = CANDIDATE_PATH, station_csv: str | Path = STATION_PATH) -> pd.DataFrame:
    """Measure real joblib loading and process RSS with at most one forest resident."""
    candidate = Candidate(model_dir, station_csv)
    profiles = []
    for target in TARGETS:
        path, checksum = candidate.model_file(target)
        _, profile = _model_predict(path, target, None, candidate.stations, checksum=checksum,
                                    expected_trees=candidate.settings["rf_params"]["n_estimators"])
        profiles.append(profile)
    return pd.DataFrame(profiles)


def _fetch_live_weather(targets: list[datetime], started: datetime, label: str | None, notes: list[str]) -> list[ForecastInput]:
    if label is None:
        notes.append("kma_rainfall_label_unconfigured")
        return []
    try:
        key = load_kma_api_key()
    except WeatherError:
        notes.append("kma_key_unconfigured")
        return []
    newest = latest_forecast_issue(started)
    previous = latest_forecast_issue(newest - timedelta(seconds=1), delay=timedelta(0))
    rows = []
    missing = set(targets)
    for issued in (newest, previous):
        eligible = sorted(target for target in missing if target >= issued)
        if not eligible:
            continue
        try:
            batch = fetch_forecast(key, issued, eligible[0],
                                   hours=int((eligible[-1] - eligible[0]) / HOUR) + 1, rainfall_label=label)
        except WeatherError as exc:
            notes.append(f"kma_api_failed {issued.isoformat()} {exc}")
            continue
        for row in map(ForecastInput.from_api, batch):
            rows.append(row)
            if row.usable():
                missing.discard(row.target)
    return rows


def _weather_fields(grid: pd.DataFrame, rows: list[ForecastInput], as_of: datetime) -> pd.DataFrame:
    targets = sorted(grid["target_at"].unique().tolist())
    choices = select_forecasts(rows, targets, as_of)
    result = []
    for timestamp in targets:
        issued = choices.get(timestamp, [])
        chosen = next((row for row in issued if row.usable()), None)
        reason = "latest_complete_forecast"
        if not chosen:
            reason = "no_available_forecast" if not issued else "incomplete_or_unaligned_forecast"
        elif chosen != issued[0]:
            reason = "older_complete_forecast"
        result.append({
            "target_at": timestamp, "weather_source": chosen.source if chosen else "legacy_model",
            "weather_status": reason, "weather_issued_at": chosen.issued if chosen else None,
            "weather_received_at": chosen.received if chosen else None,
            "강수확률": chosen.probability if chosen else None,
            "weather_recorded_at": chosen.recorded if chosen else None,
            **dict(zip(WEATHER_LIMITS, chosen.values if chosen else (None,) * len(WEATHER_LIMITS), strict=True)),
        })
    return pd.DataFrame(result).set_index("target_at").reindex(grid["target_at"]).reset_index(drop=True)


def _predict_paths(candidate: Candidate, grid: pd.DataFrame, features: pd.DataFrame, use_candidate: pd.Series,
                   fallback_generation: str, cutoff: datetime) -> tuple[pd.DataFrame, pd.DataFrame, str | None]:
    predictions = {}
    profiles = []
    legacy_version = None
    legacy_paths = {}
    if not use_candidate.all():
        rent, returns, legacy = get_latest_model_paths(model_generation=fallback_generation)
        trained_through = legacy.get("training_end")
        earliest = legacy.get("model_date")
        if ((trained_through and pd.Timestamp(trained_through).date() >= cutoff.date())
                or (earliest and pd.Timestamp(earliest).date() > cutoff.date())):
            raise ValueError("대체 모델 학습 기간이 예측 기준 시각 이전이어야 합니다.")
        _check_model_timestamp(legacy.get("created_at"), cutoff, "대체")
        legacy_paths = dict(zip(TARGETS, (rent, returns), strict=True))
        legacy_version = legacy.get("model_version") or fallback_generation
    candidate_files = {target: candidate.model_file(target, as_of=cutoff) for target in TARGETS} if use_candidate.any() else {}
    for target in TARGETS:
        values = np.empty(len(grid), dtype=float)
        if candidate_files:
            model_path, checksum = candidate_files[target]
            candidate_x = prepare_rf_features(features.loc[use_candidate], target, WEATHER_LAG_FEATURES)
            values[use_candidate], profile = _model_predict(
                model_path, target, candidate_x, candidate.stations, checksum=checksum,
                expected_trees=candidate.settings["rf_params"]["n_estimators"],
            )
            profiles.append({"model_version": candidate.settings["version"], **profile})
        if legacy_paths:
            legacy = grid.loc[~use_candidate].rename(columns={"대여소_ID": TARGETS[target][0]})
            legacy_x = prepare_features(legacy, TARGETS[target])
            values[~use_candidate], profile = _model_predict(legacy_paths[target], target, legacy_x, candidate.stations)
            profiles.append({"model_version": legacy_version, **profile})
        predictions[target] = values
    return demand.format_demand_predictions(grid, predictions["대여"], predictions["반납"]), pd.DataFrame(profiles), legacy_version


def run_weather_candidate_prediction(
    target_date: str | None = None, *, hours=range(24), as_of: datetime | None = None,
    rainfall_label: str | None = None, model_dir: str | Path = CANDIDATE_PATH,
    station_csv: str | Path = STATION_PATH, fallback_generation: str = "2.0",
    output_dir: str | Path | None = None, database_url: str | None = None,
) -> WeatherPredictionResult:
    """Make a single KST day's forecasts. Explicit as_of replays only archived inputs."""
    now = datetime.now(KST)
    if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None or as_of > now):
        raise ValueError("as_of는 미래가 아닌 시간대 포함 시각이어야 합니다.")
    live = as_of is None
    cutoff = now if live else as_of.astimezone(KST)
    day = pd.Timestamp(target_date or cutoff.date()).normalize()
    if day.tzinfo is not None or day.date() < cutoff.date():
        raise ValueError("예측 날짜는 기준 시각 당일 또는 이후의 KST 날짜여야 합니다.")
    label = rainfall_label if rainfall_label is not None else (load_secret("KMA_FORECAST_RAINFALL_LABEL") or None)
    if label not in {None, "start", "end"}:
        raise ValueError("rainfall_label에는 검증된 start 또는 end를 지정하세요.")
    folder = Path(output_dir) if output_dir is not None else demand.WEATHER_PREDICTION_DIR
    if output_dir is None and not live:
        folder /= "replay"
    if folder.resolve() == demand.OUTPUT_DIR.resolve():
        raise ValueError("후보 예측 결과는 기존 운영 CSV와 별도 폴더에 저장하세요.")
    candidate = Candidate(model_dir, station_csv)
    if cutoff.date() <= pd.Timestamp(candidate.settings["final_training_end"]).date():
        raise ValueError("후보 최종 학습 기간의 관측값을 포함하는 시점은 재현할 수 없습니다.")
    grid = demand.build_prediction_grid(sorted(candidate.stations), day, day, hours)
    grid["target_at"] = (grid["기준_날짜"] + pd.to_timedelta(grid["기준_시간대"], unit="h")).dt.tz_localize(KST)
    grid = grid.loc[(grid["target_at"] + HOUR).gt(cutoff)].reset_index(drop=True)
    if grid.empty:
        raise ValueError("기준 시각 이후에 남은 예측 시간대가 없습니다.")
    notes = []
    rows = _fetch_live_weather(sorted(grid["target_at"].unique().tolist()), cutoff, label, notes) if live else []
    if live:
        cutoff = datetime.now(KST)  # Never credit the API response to request-start time.
        grid = grid.loc[(grid["target_at"] + HOUR).gt(cutoff)].reset_index(drop=True)
        if grid.empty:
            raise ValueError("기상 조회 중 마지막 예측 시간대가 종료되었습니다.")
    targets = sorted(grid["target_at"].unique().tolist())
    slots, events = pd.DataFrame(), []
    try:
        database_url = database_url if database_url is not None else load_neon_database_url()
    except LiveOperationsError:
        notes.append("neon_unconfigured")
    else:
        try:
            rows = read_stored_forecasts(database_url, targets, cutoff) + rows
        except (DatabaseError, OSError, LiveOperationsError) as exc:
            notes.append(f"neon_forecasts_unavailable {type(exc).__name__}")
        try:
            slots, events = read_recent_usage(database_url, targets, cutoff)
        except (DatabaseError, OSError, LiveOperationsError) as exc:
            notes.append(f"neon_usage_unavailable {type(exc).__name__}")
    weather = _weather_fields(grid, rows, cutoff)
    lags, lag_status = usage_features(grid, slots, events, cutoff)
    features = grid.rename(columns={"대여소_ID": "정류소_ID"}).join(weather[list(WEATHER_LIMITS)]).join(lags)
    use_candidate = weather["weather_source"].ne("legacy_model")
    report = {"candidate_rows": int(use_candidate.sum()), "fallback_rows": int((~use_candidate).sum()),
              "as_of": cutoff.isoformat(), "input_notes": notes}
    print(json.dumps(report, ensure_ascii=False), flush=True)
    forecast, profile, legacy_version = _predict_paths(candidate, grid, features, use_candidate, fallback_generation, cutoff)
    audit = grid[[*demand.PREDICTION_KEYS, "target_at"]].join(weather).join(lags).join(lag_status)
    audit["as_of"] = cutoff
    audit["run_mode"] = "live" if live else "replay"
    audit["model_version"] = np.where(use_candidate, candidate.settings["version"], legacy_version)
    audit["usage_source"] = "neon" if not any(note.startswith(("neon_unconfigured", "neon_usage_unavailable")) for note in notes) else "unavailable"
    audit["input_notes"] = " | ".join(notes)

    folder.mkdir(parents=True, exist_ok=True)
    stem = f"demand_forecast_{day:%Y%m%d}"
    files = {f"{stem}_audit.csv": audit, f"{stem}_profile.csv": profile, f"{stem}.csv": forecast}
    with TemporaryDirectory(prefix=".weather-prediction-", dir=folder) as staging:
        for name, frame in files.items():
            (Path(staging) / name).write_text(frame.to_csv(index=False), encoding="utf-8-sig")
        for name in files:
            (Path(staging) / name).replace(folder / name)
    return WeatherPredictionResult(forecast, audit, profile, folder / f"{stem}.csv", cutoff)
