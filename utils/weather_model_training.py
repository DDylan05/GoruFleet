"""Fit and verify the two selected weather/lag forests without refitting their evaluation."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from platform import python_version
from tempfile import TemporaryDirectory
from time import perf_counter

import joblib
import numpy as np
import pandas as pd
import sklearn
from scipy import __version__ as scipy_version, sparse
from sklearn.ensemble import RandomForestRegressor
from sklearn.pipeline import Pipeline

from utils import daily_model_pipeline as daily
from utils import weather_demand_experiment as experiment


CANDIDATE_DIR = daily.MODEL_DIR / "weather_lags_candidate"
MODEL_NAMES = {"대여": "rental", "반납": "return"}
METRIC_COLS = ["MAE", "RMSE", "R²", "평균 편향(예측−실제)"]
METRIC_DTYPES = {column: "string" for column in METRIC_COLS}
EVALUATION_COLS = ["대상", "모델", "검증방식", "사용 기상", *METRIC_COLS, "학습 행 수", "검증 행 수"]


def _read_csv(path: Path, **kwargs) -> tuple[pd.DataFrame, dict]:
    content = path.read_bytes()
    table = pd.read_csv(io.BytesIO(content), encoding="utf-8-sig", **kwargs)
    return table, {"file": path.name, "sha256": hashlib.sha256(content).hexdigest()}


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _selected_evaluation(table: pd.DataFrame, training_rows: int, validation_rows: int) -> pd.DataFrame:
    missing = set(EVALUATION_COLS) - set(table.columns)
    if missing:
        raise ValueError(f"기존 실험 성능표의 필수 컬럼이 없습니다: {sorted(missing)}")
    selected = table.loc[table["모델"].eq(experiment.WEATHER_LAGS), EVALUATION_COLS].copy()
    if (
        len(selected) != len(MODEL_NAMES) or set(selected["대상"]) != set(MODEL_NAMES)
        or not selected["검증방식"].eq(experiment.EXPERIMENT_MODE).fillna(False).all()
        or not selected["사용 기상"].eq("과거 실측").fillna(False).all()
    ):
        raise ValueError("기존 성능표에 선정 모델의 실측 기상 대여·반납 결과가 각각 한 행씩 필요합니다.")
    # Validate the metric values while preserving the experiment's original decimal text.
    numeric_metrics = selected[METRIC_COLS].apply(pd.to_numeric, errors="raise")
    for column in ["학습 행 수", "검증 행 수"]:
        selected[column] = pd.to_numeric(selected[column], errors="raise")
    if (
        numeric_metrics.isna().any().any() or not np.isfinite(numeric_metrics).all().all()
        or numeric_metrics[["MAE", "RMSE"]].lt(0).any().any()
    ):
        raise ValueError("기존 실험 성능표의 지표를 확인하세요.")
    if not selected["학습 행 수"].eq(training_rows).fillna(False).all() or not selected["검증 행 수"].eq(validation_rows).fillna(False).all():
        raise ValueError("기존 실험 성능표와 현재 데이터의 학습·검증 행 수가 다릅니다.")
    return selected.set_index("대상").loc[list(MODEL_NAMES)].reset_index()


@contextmanager
def _training_lock(run_dir: Path):
    # The OS releases this lock if a notebook kernel exits or is interrupted.
    with (run_dir / ".training.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f"같은 버전이 이미 실행 중이거나 잠금을 열 수 없습니다: {run_dir}") from exc
        else:
            import fcntl

            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(f"같은 버전이 이미 실행 중이거나 잠금을 열 수 없습니다: {run_dir}") from exc
        yield


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, content: dict) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _duration(seconds: float) -> str:
    return str(timedelta(seconds=round(seconds)))


def _fit_model(features: pd.DataFrame, target: pd.Series, batch_size: int, label: str) -> Pipeline:
    started = perf_counter()
    pipeline = experiment.make_experiment_forest(label, experiment.WEATHER_LAG_FEATURES)
    forest = pipeline.named_steps["model"]
    total = forest.n_estimators
    print(f"[{label}] 입력 변환 중 · {len(features):,}행 · 트리 {total}개", flush=True)
    encoded = pipeline.named_steps["preprocessor"].fit_transform(features)
    matrix = sparse.csc_matrix(encoded, dtype=np.float32) if sparse.issparse(encoded) else np.asarray(encoded, dtype=np.float32)
    del encoded
    y = target.to_numpy(dtype=np.float64)
    forest.set_params(warm_start=True)
    fitting_started = perf_counter()
    for batch_start in range(0, total, batch_size):
        done = min(batch_start + batch_size, total)
        forest.set_params(n_estimators=done)
        forest.fit(matrix, y)
        now = perf_counter()
        remaining = (now - fitting_started) * (total - done) / done
        print(
            f"[{label}] {done}/{total} ({100 * done / total:.1f}%) · "
            f"경과 {_duration(now - started)} · 학습 예상 잔여 {_duration(remaining)}",
            flush=True,
        )
    forest.set_params(warm_start=False)
    return pipeline


def _verify_model(
    directory: Path, label: str, run_id: str, rf_params: dict, smoke: pd.DataFrame,
) -> dict:
    stem = MODEL_NAMES[label]
    path = directory / f"{stem}_rf.joblib"
    metadata = _read_json(directory / "metadata.json")
    if (
        metadata["settings_sha256"] != run_id or metadata["target"] != label
        or metadata["sha256"] != _sha256(path) or metadata["features"] != list(smoke.columns)
    ):
        raise ValueError(f"{label} 저장 모델의 설정 또는 파일 무결성이 일치하지 않습니다: {path}")
    model = joblib.load(path)
    forest = model.named_steps["model"] if isinstance(model, Pipeline) else None
    if (
        not isinstance(forest, RandomForestRegressor) or list(model.feature_names_in_) != list(smoke.columns)
        or len(forest.estimators_) != rf_params["n_estimators"] or forest.warm_start
        or any(forest.get_params()[name] != value for name, value in rf_params.items())
    ):
        raise ValueError(f"{label} 저장 모델의 입력 스키마 또는 Random Forest 설정이 다릅니다: {path}")
    actual = model.predict(smoke)
    expected = np.asarray(metadata["smoke_predictions"])
    if actual.shape != expected.shape or not np.isfinite(actual).all() or not np.allclose(actual, expected, rtol=1e-9, atol=1e-9):
        raise ValueError(f"{label} 저장 모델을 다시 읽은 뒤 예측 검증에 실패했습니다: {path}")
    return metadata


def _save_model(
    output: Path, features: pd.DataFrame, values: pd.Series, smoke: pd.DataFrame,
    label: str, run_id: str, rf_params: dict, batch_size: int,
) -> dict:
    started = perf_counter()
    model = _fit_model(features, values, batch_size, label)
    output_name = f"{MODEL_NAMES[label]}_rf.joblib"
    print(f"[{label}] 학습 완료 · 모델 저장 및 재로딩 검증 중", flush=True)
    with TemporaryDirectory(prefix=f".{MODEL_NAMES[label]}-", dir=output.parent) as temporary:
        staged = Path(temporary) / "model"
        staged.mkdir()
        model_path = staged / output_name
        predictions = model.predict(smoke)
        if not np.isfinite(predictions).all():
            raise ValueError(f"{label} 모델의 검증용 예측에 유효하지 않은 값이 있습니다.")
        joblib.dump(model, model_path)
        del model
        metadata = {
            "target": label, "settings_sha256": run_id, "features": list(smoke.columns),
            "sha256": _sha256(model_path), "smoke_predictions": predictions.tolist(),
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "elapsed_seconds": round(perf_counter() - started, 3),
        }
        _save_json(staged / "metadata.json", metadata)
        _verify_model(staged, label, run_id, rf_params, smoke)
        staged.rename(output)
    print(f"[{label}] 저장 검증 완료 · {output / output_name}", flush=True)
    return metadata


def _train_pair(
    run_dir: Path, settings: dict, evaluation: pd.DataFrame, panel: pd.DataFrame, batch_size: int,
) -> dict:
    settings_path = run_dir / "training_settings.json"
    evaluation_path = run_dir / "evaluation_metrics.csv"
    manifest_path = run_dir / "manifest.json"
    if not settings_path.exists():
        if any((run_dir / stem).exists() for stem in MODEL_NAMES.values()) or manifest_path.exists():
            raise ValueError("기존 모델의 학습 설정 파일이 없습니다. 기존 파일을 보존하려면 새 version을 지정하세요.")
        _save_json(settings_path, settings)
    if _read_json(settings_path) != settings:
        raise ValueError("이 버전의 입력 데이터 또는 설정이 다릅니다. 기존 파일을 보존하려면 새 version을 지정하세요.")
    run_id = _sha256(settings_path)

    if not evaluation_path.exists():
        temporary = evaluation_path.with_suffix(".csv.tmp")
        evaluation.to_csv(temporary, index=False, encoding="utf-8-sig")
        temporary.replace(evaluation_path)
    saved_evaluation = pd.read_csv(evaluation_path, encoding="utf-8-sig", dtype=METRIC_DTYPES)
    pd.testing.assert_frame_equal(saved_evaluation, evaluation, check_dtype=False, check_exact=True)
    evaluation_hash = _sha256(evaluation_path)

    saved = {}
    sample_rows = panel.iloc[::max(1, len(panel) // 16)].head(16)
    for label, stem in MODEL_NAMES.items():
        output = run_dir / stem
        if not output.exists() and manifest_path.exists():
            raise ValueError(f"완료 기록이 있는 버전에서 {label} 모델을 찾지 못했습니다: {output}")
        sample = experiment.prepare_rf_features(sample_rows, label, experiment.WEATHER_LAG_FEATURES)
        if output.exists():
            metadata = _verify_model(output, label, run_id, settings["rf_params"], sample)
            print(f"[{label}] 완료 모델 재사용 · {output / (stem + '_rf.joblib')}", flush=True)
        else:
            features = experiment.prepare_rf_features(panel, label, experiment.WEATHER_LAG_FEATURES)
            metadata = _save_model(output, features, panel[label], sample, label, run_id, settings["rf_params"], batch_size)
            del features
        saved[stem] = {
            "path": f"{stem}/{stem}_rf.joblib", "sha256": metadata["sha256"],
            "metadata": f"{stem}/metadata.json", "metadata_sha256": _sha256(output / "metadata.json"),
        }

    manifest = {
        "version": settings["version"], "models": saved,
        "settings": {"path": settings_path.name, "sha256": run_id},
        "evaluation": {"path": evaluation_path.name, "sha256": evaluation_hash},
    }
    if not manifest_path.exists():
        _save_json(manifest_path, manifest)
    if _read_json(manifest_path) != manifest:
        raise ValueError(f"완료 기록과 모델 또는 결과 파일이 일치하지 않습니다: {manifest_path}")
    for artifact in [manifest["settings"], manifest["evaluation"], *saved.values()]:
        if _sha256(run_dir / artifact["path"]) != artifact["sha256"]:
            raise ValueError(f"최종 파일 검증 중 내용이 바뀌었습니다: {artifact['path']}")
        if "metadata" in artifact and _sha256(run_dir / artifact["metadata"]) != artifact["metadata_sha256"]:
            raise ValueError(f"최종 파일 검증 중 내용이 바뀌었습니다: {artifact['metadata']}")
    return manifest


def train_weather_candidate(
    demand_csv: str | Path = "outputs/live_training/live_training_20260919_20261217.csv",
    weather_csv: str | Path = "outputs/weather/gangseo_weather_20260919_20261217_hourly.csv",
    station_csv: str | Path = "outputs/station_ids_v2.csv",
    evaluation_csv: str | Path = "outputs/experiments/weather_model_metrics_20261221.csv",
    *,
    version: str = "rf-weather-lags-20261217",
    train_start: str = "2026-09-19",
    validation_start: str = "2026-12-04",
    data_end: str = "2026-12-17",
    expected_station_count: int = 188,
    batch_size: int = 15,
    shutdown_after_success: bool = False,
) -> dict:
    """Refit on all valid rows and preserve the selected model's prior holdout scores."""
    started = perf_counter()
    try:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", version):
            raise ValueError("version은 영문자, 숫자, 하이픈, 밑줄로 지정하세요.")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("batch_size는 양의 정수여야 합니다.")
        if shutdown_after_success and os.name != "nt":
            raise RuntimeError("자동 종료를 사용하려면 Windows의 Jupyter 커널에서 실행하세요.")
        first, cutoff, last = (pd.Timestamp(day).normalize() for day in (train_start, validation_start, data_end))
        if not first < cutoff <= last:
            raise ValueError("학습 시작일, 검증 시작일, 데이터 종료일의 순서를 확인하세요.")

        run_dir = CANDIDATE_DIR / version
        run_dir.mkdir(parents=True, exist_ok=True)
        with _training_lock(run_dir):
            print("이용·기상·정류소와 기존 검증 결과 확인 중", flush=True)
            raw_demand, demand_meta = _read_csv(Path(demand_csv))
            raw_weather, weather_meta = _read_csv(Path(weather_csv))
            raw_stations, stations_meta = _read_csv(Path(station_csv), dtype={"station_id": "string"})
            metrics, metrics_meta = _read_csv(Path(evaluation_csv), dtype=METRIC_DTYPES)
            roster = raw_stations["station_id"].str.strip()
            station_ids = set(roster.dropna()) - {""}
            if len(roster) != len(station_ids) or len(station_ids) != expected_station_count:
                raise ValueError(f"중복과 결측이 없는 정류소 {expected_station_count}개가 필요합니다.")
            panel = experiment.prepare_weather_experiment(
                raw_demand, raw_weather, station_ids=station_ids, rainfall_interval="already_aligned",
                train_start=first.date().isoformat(), validation_end=last.date().isoformat(), include_moving_average=False,
            )
            del raw_demand, raw_weather
            evaluation_train_rows = int(panel["기준_날짜"].lt(cutoff).sum())
            validation_rows = len(panel) - evaluation_train_rows
            if not evaluation_train_rows or not validation_rows:
                raise ValueError("실험 학습 구간과 검증 구간에 각각 유효 데이터가 필요합니다.")
            evaluation = _selected_evaluation(metrics, evaluation_train_rows, validation_rows)
            settings = {
                "schema_version": 1, "version": version, "model": experiment.WEATHER_LAGS,
                "final_training_start": panel["기준_날짜"].min().date().isoformat(),
                "final_training_end": panel["기준_날짜"].max().date().isoformat(),
                "data_start": first.date().isoformat(), "data_end": last.date().isoformat(),
                "final_training_rows": len(panel), "station_count": len(station_ids),
                "prior_evaluation": {
                    "source": "existing_holdout_metrics", "weather": "historical_observations",
                    "evaluation_training_start": first.date().isoformat(),
                    "evaluation_training_end": (cutoff - pd.Timedelta(days=1)).date().isoformat(),
                    "validation_start": cutoff.date().isoformat(), "validation_end": last.date().isoformat(),
                    "training_rows": evaluation_train_rows, "validation_rows": validation_rows,
                    "final_refit_evaluated": False, "forecast_weather_evaluated": False,
                },
                "inputs": {"demand": demand_meta, "weather": weather_meta, "stations": stations_meta, "evaluation": metrics_meta},
                "rainfall_interval": "already_aligned", "lag_hours": list(experiment.LAG_HOURS),
                "lag_missing_value": -1, "numeric_features": experiment.WEATHER_LAG_FEATURES,
                "categorical_features": experiment.TARGETS, "rf_params": daily.RF_PARAMS.copy(),
                "library_versions": {
                    "python": python_version(), "scikit_learn": sklearn.__version__, "pandas": pd.__version__,
                    "numpy": np.__version__, "scipy": scipy_version, "joblib": joblib.__version__,
                },
            }
            print(f"최종 학습 {len(panel):,}행 · 정류소 {len(station_ids)}개 · 기존 검증 {validation_rows:,}행", flush=True)
            manifest = _train_pair(run_dir, settings, evaluation, panel, batch_size)
        print(f"모델 2개와 결과 파일 저장 검증 완료 · 전체 경과 {_duration(perf_counter() - started)} · {run_dir}", flush=True)
        if shutdown_after_success:
            print("Windows 정상 종료를 요청합니다.", flush=True)
            subprocess.run(["shutdown.exe", "/s", "/t", "0"], check=True)
        return {"output_dir": str(run_dir), "manifest": manifest}
    except KeyboardInterrupt:
        print("학습이 중단되었습니다. 같은 version으로 실행하면 검증을 마친 모델을 재사용합니다.", flush=True)
        raise
    except Exception as exc:
        print(f"실행 실패 ({type(exc).__name__}): {exc}", flush=True)
        raise
