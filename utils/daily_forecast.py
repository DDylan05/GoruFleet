"""Immutable day-ahead forecasts and time-safe evaluation of saved local runs."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
from shutil import copyfile
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from utils import demand_predictor
from utils.live_data_probe import KST
from utils.live_inventory import DEMAND, KEYS
from utils.live_operations import check_operations_database, load_neon_database_url
from utils.operations_simulator import load_prediction_data


def day_path(day, target, kind="baseline"):
    return demand_predictor.WEATHER_PREDICTION_DIR / kind / (target or "local") / f"{day:%Y%m%d}"


def forecast_path(folder, day):
    return folder / f"demand_forecast_{day:%Y%m%d}.csv"


def baseline_folder(day, target):
    original = day_path(day, target)
    candidate = original.with_name(original.name + "-candidate")
    return candidate if (candidate / "manifest.json").is_file() else original


def complete_day(frame, day):
    return (len(frame) == 4512 and frame["대여소_ID"].nunique() == 188
            and not frame.isna().any().any() and not frame.duplicated(KEYS).any()
            and frame["기준_시간대"].isin(range(24)).all()
            and frame["기준_날짜"].eq(pd.Timestamp(day)).all())


def read_baseline(day, target, cutoff):
    day = pd.Timestamp(day)
    folder = baseline_folder(day, target)
    empty = pd.DataFrame(columns=["기준_날짜", *KEYS, *DEMAND])
    try:
        metadata = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        created = pd.Timestamp(metadata["generated_at"])
        if (metadata["target"] != target or metadata["day"] != str(day.date())
                or created > cutoff or created >= day.tz_localize(KST)):
            return empty
        frame = load_prediction_data(forecast_path(folder, day))
        if not complete_day(frame, day):
            return empty
        return frame.assign(generated_at=created)
    except (KeyError, ValueError, OSError, TypeError):
        return empty


def generate_baseline(day=None, *, rainfall_label=None, prefer_candidate=False):
    from utils.live_refresh import _worker_lock
    from utils.weather_demand_predictor import run_weather_candidate_prediction

    now = datetime.now(KST)
    day = date.fromisoformat(day) if day else now.date() + timedelta(days=1)
    url = load_neon_database_url()
    target = check_operations_database(url)["database_target"]
    folder = baseline_folder(day, target)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with _worker_lock(folder.parent) as locked:
        if not locked:
            raise RuntimeError("일일 기준 예측을 이미 생성 중입니다.")
        if folder.exists():
            if read_baseline(day, target, now).empty:
                raise ValueError("기존 기준 예측 검증 실패. 원본 폴더를 확인하세요.")
            previous = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            if not prefer_candidate or previous["weather_source"].get("legacy_model") != 4512 or folder.name.endswith("-candidate"):
                return folder
            folder = folder.with_name(folder.name + "-candidate")
        if day <= now.date():
            raise ValueError("기준 예측은 운영일 시작 전에만 생성할 수 있습니다.")
        with TemporaryDirectory(dir=folder.parent) as tmp:
            pending = Path(tmp)
            run_weather_candidate_prediction(day.isoformat(), output_dir=pending, database_url=url, rainfall_label=rainfall_label)
            path = forecast_path(pending, day)
            frame = load_prediction_data(path)
            audit = pd.read_csv(path.with_name(path.stem + "_audit.csv"))
            generated = datetime.now(KST)
            timestamps = pd.to_datetime(audit["as_of"], utc=True, format="mixed")
            if (not complete_day(frame, day)
                    or len(audit) != len(frame) or len(frame.merge(audit, on=KEYS, validate="one_to_one")) != len(frame)
                    or not timestamps.le(generated).all() or generated.date() >= day):
                raise ValueError("운영일 이전에 188개 정류소의 24시간 예측을 확보하지 못했습니다.")
            metadata = {"day": str(day), "target": target, "generated_at": generated.isoformat(),
                        "rows": len(frame), "as_of": audit["as_of"].iloc[0]}
            for field in ("model_version", "weather_source", "usage_source"):
                metadata[field] = audit[field].value_counts().to_dict()
            if folder.name.endswith("-candidate") and metadata["weather_source"].get("legacy_model") == 4512:
                raise ValueError("후보 모델에 사용할 수 있는 기상 예보가 없습니다. 기존 기준 예측을 유지합니다.")
            (pending / "manifest.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.rename(folder)
    return folder


def baseline_for(analysis):
    publication = analysis.publication
    if publication is None:
        return analysis.prediction.iloc[:0]
    return read_baseline(analysis.day, publication.database_target, publication.cutoff)


def eligible_forecasts(analysis, baseline):
    """Only use forecasts completed before the target hour. Unknown creation times are excluded."""
    from utils.live_display_history import previous_generations
    frames = [] if baseline.empty else [baseline]
    publication = analysis.publication
    if publication:
        for _, _, folder in previous_generations(publication, analysis.day, publication.cutoff):
            if folder.name.startswith("stock-"):
                continue
            try:
                meta = json.loads((folder / "publication.json").read_text(encoding="utf-8"))
                created = pd.Timestamp(meta["published_at"])
                if created > publication.cutoff or meta["database_target"] != publication.database_target:
                    continue
                data = load_prediction_data(forecast_path(folder, analysis.day))
                starts = analysis.day.tz_localize(KST) + pd.to_timedelta(data["기준_시간대"], unit="h")
                frames.append(data.loc[data["기준_날짜"].eq(analysis.day) & starts.gt(created)].assign(generated_at=created))
            except (KeyError, ValueError, OSError, TypeError):
                continue
    if not frames:
        return analysis.prediction.iloc[:0]
    return pd.concat(frames).sort_values("generated_at").drop_duplicates(KEYS, keep="last")


def recent_pairs(analysis, forecast, hours=3, station=None):
    if analysis.reference_at is None:
        return pd.DataFrame(columns=["hour", "rent", "return", *DEMAND])
    end = analysis.reference_at.hour
    events = analysis.events.loc[analysis.events["hour"].between(max(0, end-hours), end-1)]
    if station is not None:
        events = events.loc[events["station_id"].eq(station)]
    predictions = forecast.rename(columns={"대여소_ID": "station_id", "기준_시간대": "hour"})
    return events.merge(predictions, on=["station_id", "hour"], validate="one_to_one")


def paired_totals(pairs):
    totals = []
    for fields in (["rent", "대여예측건수"], ["return", "반납예측건수"]):
        totals.extend(pairs[fields].dropna().sum(min_count=1).tolist())
    return totals


def save_case(day):
    from utils.live_dashboard_data import read_dashboard_window
    day = date.fromisoformat(day)
    now = datetime.now(KST)
    url = load_neon_database_url()
    target = check_operations_database(url)["database_target"]
    baseline = read_baseline(day, target, now)
    if day >= now.date() or baseline.empty:
        raise ValueError("종료된 운영일과 완전한 일일 기준 예측이 필요합니다.")
    folder = day_path(day, target, "cases")
    if folder.exists():
        return folder
    window = read_dashboard_window(url, day - timedelta(days=1), day, as_of=now)
    slots = window["slots"]
    events = window["events"].loc[lambda data: data["day"].eq(day)]
    if (len(slots.loc[slots["status"].eq("success")].drop_duplicates(["day", "hour"])) != 48
            or len(events.groupby("hour")[["rent", "return"]].sum(min_count=1).dropna()) != 24):
        raise ValueError("전일·당일 수집 완전성 또는 24시간 대여·반납 실적을 확인하지 못했습니다.")
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent) as tmp:
        for name, data in (("baseline", baseline), ("events", events), ("slots", slots)):
            data.to_csv(Path(tmp) / f"{name}.csv", index=False, encoding="utf-8-sig")
        source = baseline_folder(day, target)
        copyfile(source / "manifest.json", Path(tmp) / "manifest.json")
        forecast = forecast_path(source, day)
        copyfile(forecast.with_name(f"{forecast.stem}_audit.csv"), Path(tmp) / "baseline_audit.csv")
        Path(tmp).rename(folder)
    return folder


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--day", help="YYYY-MM-DD, defaults to tomorrow in KST")
    options.add_argument("--save-case", metavar="YYYY-MM-DD")
    parser.add_argument("--rainfall-label", choices=["start", "end"])
    parser.add_argument("--prefer-candidate", action="store_true", help="Keep an all-fallback run and save an improved pre-day version separately.")
    args = parser.parse_args()
    print(save_case(args.save_case) if args.save_case else generate_baseline(
        args.day, rainfall_label=args.rainfall_label, prefer_candidate=args.prefer_candidate,
    ))
