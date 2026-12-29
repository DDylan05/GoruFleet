"""Package only local publication inputs, display tables and simulated plans."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
import json

import pandas as pd

from utils.daily_forecast import baseline_for, eligible_forecasts
from utils.live_analysis import load_live_analysis
from utils.live_display_history import read_day_records, rolling_chart_forecast
from utils.live_refresh import read_publication, read_published_inputs, report_publications

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "public_demo" / "analysis.zip"
FRAMES = (
    "prediction",
    "forecast_weather",
    "observed_weather",
    "events",
    "source_slots",
    "latest_stock",
    "projection",
    "stations",
    "stock_history",
    "inventory_history",
    "opening_stock",
)
TIMES = (
    "day",
    "reference_at",
    "prepared_at",
    "observed_at",
    "usage_at",
    "forecast_file_at",
    "demand_cutoff",
)


def historical_usage(pub, window):
    # Older runs lack a publication manifest. Include observed usage only when a local
    # successful publication log and an identical stock observation establish continuity.
    frames = {"events": [], "slots": []}
    log = ROOT / "outputs/runtime_logs/live_refresh.log"
    records = []
    if log.exists():
        for line in log.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                records.append(item)
    latest_stock = window["stock"].set_index(["observed_at", "station_id"]).bike_count
    for record in records:
        if record.get("status") != "published":
            continue
        for folder in sorted(pub.folder.parent.glob(f"run-{int(record['run_id'])}-*")):
            stock = pd.read_csv(folder / "stock.csv.gz")
            stock.observed_at = pd.to_datetime(stock.observed_at, utc=True)
            old = stock.set_index(["observed_at", "station_id"]).bike_count
            if not len(old) or not latest_stock.reindex(old.index).eq(old).all():
                continue
            for name in frames:
                part = pd.read_csv(folder / f"{name}.csv.gz")
                part.day = pd.to_datetime(part.day).dt.date
                part.updated_at = pd.to_datetime(
                    part.updated_at, utc=True, format="mixed"
                )
                frames[name].append(part)
    daily = {}
    for (day, _), archived in report_publications(pub, pub.stock_at.date()).items():
        if day != pub.stock_at.date() and (day not in daily or archived.published_at > daily[day].published_at):
            daily[day] = archived
    for archived in daily.values():
        archived_window, _ = read_published_inputs(archived)
        for name in frames:
            same_day = archived_window[name]["day"].eq(archived.stock_at.date())
            frames[name].append(archived_window[name].loc[same_day])
    for name, parts in frames.items():
        keys = ["day", "hour", "station_id"] if name == "events" else ["day", "hour"]
        # A later saved version replaces its entire day, including rows that disappeared.
        by_day = {}
        for part in [*parts, window[name]]:
            for day, group in part.groupby("day"):
                if 0 <= (pub.stock_at.date() - day).days < 7:
                    by_day[day] = group
        frame = (
            pd.concat(by_day.values(), ignore_index=True)
            if by_day
            else window[name].iloc[:0]
        )
        assert not frame.duplicated(keys).any()
        yield "history_" + name, frame


def export_snapshot(pub, destination=DEST):
    if pub is None or pub.published_at is None:
        raise ValueError("완료된 로컬 발행본이 필요합니다.")
    a = load_live_analysis(pub.cutoff, publication=pub)
    if a.issue:
        raise ValueError(a.issue)
    info = {
        key: getattr(a, key).isoformat() if pd.notna(getattr(a, key)) else None
        for key in TIMES
    }
    info["day"] = a.day.date().isoformat()
    info["collection_completed_at"] = pub.cutoff.isoformat()
    info["forecast_mode"] = "reused" if pub.folder.name.startswith("stock-") else "new"
    tables = {key: getattr(a, key) for key in FRAMES}
    tables["stations"] = a.stations[["대여소_ID", "대여소명", "위도", "경도"]]
    tables["forecast_weather"] = a.forecast_weather.drop_duplicates("target_at")
    earlier, weather, states = read_day_records(
        a.day, pub.cutoff, pub, a.reference_at.hour
    )
    tables.update(
        earlier=earlier,
        weather=weather.reindex(columns=["target_at", "기온", "강수량", "풍속", "습도", "강수확률"]),
        states=states,
    )
    info["has_rolling_prediction"] = True
    tables["rolling_prediction"] = rolling_chart_forecast(a)
    tables["baseline"] = baseline_for(a)
    tables["eligible"] = eligible_forecasts(a, tables["baseline"])
    window, _ = read_published_inputs(pub)
    tables.update(historical_usage(pub, window))
    info["responses"] = {}
    for stage, response in a.responses.items():
        info["responses"][stage] = {}
        for key, value in response.items():
            if isinstance(value, pd.DataFrame):
                tables[f"stage_{stage}_{key}"] = value
            else:
                info["responses"][stage][key] = value
    model = ROOT / "models/weather_lags_candidate/rf-weather-lags-20261217"
    settings = json.loads((model / "training_settings.json").read_text(encoding="utf8"))
    info["model"] = {
        key: settings[key]
        for key in (
            "version",
            "station_count",
            "final_training_start",
            "final_training_end",
        )
    }
    info["model"]["prior_evaluation"] = {
        k: settings["prior_evaluation"][k]
        for k in ("validation_start", "validation_end")
    }
    tables["metrics"] = pd.read_csv(model / "evaluation_metrics.csv")
    tmp = destination.with_suffix(".tmp")
    with ZipFile(tmp, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json", json.dumps(info, ensure_ascii=False, allow_nan=False)
        )
        for name, frame in tables.items():
            if frame is not None:
                archive.writestr(name + ".parquet", frame.to_parquet(index=False))
    tmp.replace(destination)


if __name__ == "__main__":
    export_snapshot(read_publication())
