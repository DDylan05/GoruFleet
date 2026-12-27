"""Train GoruFleet 2.0 models from a validated live training panel."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from platform import python_version
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import pandas as pd
import sklearn

from utils import daily_model_pipeline as daily
from utils.live_training_data import MODEL_COLUMNS, TrainingBuildReport


def _validate_training_panel(data: pd.DataFrame, report: TrainingBuildReport) -> pd.DataFrame:
    """Check that the panel matches the source-coverage report before fitting."""
    if report.incomplete_dates or report.unverified_station_ids:
        raise ValueError("수집 완결성과 정류소 운영 여부가 모두 확인된 학습 데이터가 필요합니다.")
    if report.return_lookback_days < 0:
        raise ValueError("선행 수집 일수는 0 이상이어야 합니다.")

    day_count = (report.requested_end - report.requested_start).days + 1
    if not daily.VALIDATION_DAYS < day_count <= daily.TRAINING_DAYS:
        raise ValueError("연속된 15~90일이 필요합니다. 마지막 14일은 검증에 사용합니다.")
    expected_dates = pd.date_range(report.requested_start, report.requested_end, freq="D")
    if tuple(expected_dates.date) != report.included_dates:
        raise ValueError("학습 보고서의 포함 날짜가 요청 기간과 다릅니다.")

    missing = [column for column in MODEL_COLUMNS if column not in data]
    if data.empty or missing:
        raise ValueError(f"학습 패널이 비었거나 필수 컬럼이 누락되었습니다. 누락 컬럼 {missing}")
    panel = data[MODEL_COLUMNS].copy()
    if panel.isna().any().any():
        raise ValueError("학습 패널에 결측값이 있습니다.")
    panel["기준_날짜"] = pd.to_datetime(panel["기준_날짜"], errors="raise").dt.normalize()
    panel["정류소_ID"] = panel["정류소_ID"].astype("string").str.strip()
    if panel["정류소_ID"].eq("").any():
        raise ValueError("학습 패널에 빈 정류소 ID가 있습니다.")
    for column in ["기준_시간대", "대여", "반납"]:
        values = pd.to_numeric(panel[column], errors="raise")
        if not (values.ge(0) & values.mod(1).eq(0)).all():
            raise ValueError(f"{column}은 0 이상의 정수여야 합니다.")
        panel[column] = values.astype("int64")
    if not panel["기준_시간대"].between(0, 23).all():
        raise ValueError("기준_시간대는 0~23 사이여야 합니다.")

    keys = MODEL_COLUMNS[:3]
    panel_dates = pd.DatetimeIndex(panel["기준_날짜"].unique()).sort_values()
    if (
        not panel_dates.equals(expected_dates)
        or panel.duplicated(keys).any()
        or len(panel) != len(expected_dates) * 24 * panel["정류소_ID"].nunique()
    ):
        raise ValueError("날짜·시간·정류소 조합이 누락되었거나 중복되었습니다.")
    if (
        len(panel) != report.row_count
        or panel["대여"].sum() != report.rent_total
        or panel["반납"].sum() != report.return_total
    ):
        raise ValueError("학습 패널의 행 수 또는 대여·반납 합계가 수집 검증 보고서와 다릅니다.")
    return panel.sort_values(keys).reset_index(drop=True)


def run_live_model_update(data: pd.DataFrame, report: TrainingBuildReport) -> dict[str, Any]:
    """Validate the panel, score the last 14 days, and publish both refitted models.

    Pass the frame and report returned together by live_training_data.build_from_neon.
    This function uses those inputs directly and does not connect to Neon.
    """
    panel = _validate_training_panel(data, report)
    start, end = report.requested_start, report.requested_end
    validation_start = end - timedelta(days=daily.VALIDATION_DAYS - 1)
    panel["요일"] = panel["기준_날짜"].dt.day_of_week

    model_specs = (
        ("rental", daily.RENTAL_FEATURES, daily.RENTAL_TARGET, "대여"),
        ("return", daily.RETURN_FEATURES, daily.RETURN_TARGET, "반납"),
    )
    datasets = {
        name: panel.rename(columns={"정류소_ID": features[0], count_column: target})
        for name, features, target, count_column in model_specs
    }
    metrics = {
        name: daily.evaluate_model(datasets[name], features, target, pd.Timestamp(validation_start))
        for name, features, target, _ in model_specs
    }

    created_at = datetime.now(timezone.utc)
    model_date = (end + timedelta(days=1)).strftime("%Y%m%d")
    version = f"v2-{model_date}-{created_at:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    registry = daily.MODEL_DIR / daily.LIVE_MODEL_SUBDIR
    version_dir = registry / version
    registry.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".staging-", dir=registry) as temp_dir:
        staging = Path(temp_dir) / "model"
        for name, features, target, _ in model_specs:
            metrics[name]["final_training_rows"] = daily.fit_final_model(
                datasets[name], features, target, staging / f"{name}_rf.joblib"
            )

        metadata = {
            "model_generation": "2.0",
            "model_version": version,
            "model_date": model_date,
            "collection_start": (start - timedelta(days=report.return_lookback_days)).isoformat(),
            "collection_end": end.isoformat(),
            "return_lookback_days": report.return_lookback_days,
            "evaluation_training_start": start.isoformat(),
            "evaluation_training_end": (validation_start - timedelta(days=1)).isoformat(),
            "training_start": start.isoformat(),
            "training_end": end.isoformat(),
            "validation_start": validation_start.isoformat(),
            "validation_end": end.isoformat(),
            "validation_days": daily.VALIDATION_DAYS,
            "station_count": int(panel["정류소_ID"].nunique()),
            "final_training_rows": len(panel),
            "rental_metrics": metrics["rental"],
            "return_metrics": metrics["return"],
            "rental_features": daily.RENTAL_FEATURES,
            "return_features": daily.RETURN_FEATURES,
            "model_params": daily.RF_PARAMS,
            "python_version": python_version(),
            "scikit_learn_version": sklearn.__version__,
            "created_at": created_at.isoformat(timespec="seconds"),
        }
        daily._write_json(staging / "metadata.json", metadata)
        manifest = staging.parent / "latest.json"
        daily._write_json(manifest, {
            "model_date": model_date,
            "model_version": version,
            "rental_model": (version_dir / "rental_rf.joblib").relative_to(daily.BASE_DIR).as_posix(),
            "return_model": (version_dir / "return_rf.joblib").relative_to(daily.BASE_DIR).as_posix(),
            "metadata": (version_dir / "metadata.json").relative_to(daily.BASE_DIR).as_posix(),
        })
        staging.rename(version_dir)
        manifest.replace(registry / "latest.json")
    return metadata
