"""Publish one local forecast and its operating inputs per completed Neon collection."""
from __future__ import annotations

import argparse
import json
import os
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import sleep

import pandas as pd
from psycopg.conninfo import make_conninfo

from utils import demand_predictor
from utils.live_data_probe import KST
from utils.live_inventory import WAITING_FOR_FORECAST, has_contiguous_stock_forecast
from utils.live_operations import _connect, database_target_id, load_neon_database_url
from utils.live_stock_history import empty_stock_history, supplement_stock_history

FAILED_RETRY_DELAY = timedelta(minutes=10)


class CollectionJournalUnavailable(RuntimeError):
    """The configured Neon branch has no hourly collector journal."""


class ForecastNotConnected(ValueError):
    """The new forecast cannot be projected from this stock observation."""


@dataclass(frozen=True)
class Publication:
    folder: Path
    run_id: int
    cutoff: datetime
    stock_at: datetime
    database_target: str | None = None
    published_at: datetime | None = None

    @property
    def forecast_path(self) -> Path:
        return self.folder / f"demand_forecast_{self.stock_at:%Y%m%d}.csv"


def refresh_root() -> Path:
    return demand_predictor.WEATHER_PREDICTION_DIR / "scheduled"


def read_refresh_status() -> dict:
    try:
        return json.loads((refresh_root() / "worker_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_publication() -> Publication | None:
    root = refresh_root()
    pointer = root / "active.json"
    if not pointer.exists():
        return None
    data = json.loads(pointer.read_text(encoding="utf-8"))
    name = data["generation"]
    if not name.startswith(("run-", "stock-")) or Path(name).name != name:
        raise ValueError("운영 예측 발행 경로가 올바르지 않습니다.")
    published_at = data.get("published_at")
    return Publication(root / name, int(data["run_id"]), datetime.fromisoformat(data["cutoff"]),
                       datetime.fromisoformat(data["stock_at"]), data.get("database_target"),
                       datetime.fromisoformat(published_at) if published_at else None)


def report_publications(active, today):
    """Offer only successfully published, same-database analyses from the recent seven days."""
    if active is None:
        return {}
    found = {}
    for path in refresh_root().glob("*/publication.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["database_target"] != active.database_target or path.parent.name != data["generation"]:
                continue
            stock = datetime.fromisoformat(data["stock_at"]).astimezone(KST)
            published = datetime.fromisoformat(data["published_at"]).astimezone(KST)
            if not 0 <= (today - stock.date()).days < 7 or stock > active.stock_at:
                continue
            item = Publication(path.parent, int(data["run_id"]), datetime.fromisoformat(data["cutoff"]), stock,
                               active.database_target, published)
            required = ["reference_rows.csv.gz", "slots.csv.gz", "events.csv.gz", "stock.csv.gz", "observed_weather.csv.gz"]
            if not item.forecast_path.is_file() or not all((path.parent / name).is_file() for name in required):
                continue
            key = (stock.date(), stock.hour)
            if key not in found or found[key].published_at < published:
                found[key] = item
        except (ValueError, OSError, TypeError, KeyError):
            continue
    return found


def read_published_inputs(publication: Publication) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    window = {name: pd.read_csv(publication.folder / f"{name}.csv.gz") for name in ("slots", "events", "stock")}
    archive = publication.folder / "stock_history.csv.gz"
    window["stock_history"] = pd.read_csv(archive) if archive.is_file() else empty_stock_history()
    weather = pd.read_csv(publication.folder / "observed_weather.csv.gz")
    for name in ("slots", "events"):
        window[name]["day"] = pd.to_datetime(window[name]["day"]).dt.date
        window[name]["updated_at"] = pd.to_datetime(window[name]["updated_at"], format="mixed", utc=True)
    for name in ("stock", "stock_history"):
        window[name]["observed_at"] = pd.to_datetime(
            window[name]["observed_at"], format="mixed", utc=True,
        ).dt.tz_convert(KST)
    for col in ("observed_at", "received_at", "rain_start_at"):
        weather[col] = pd.to_datetime(weather[col], format="mixed", utc=True).dt.tz_convert(KST)
    return window, weather


def _write_json(path: Path, payload: dict | list) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        json.dump(payload, file, ensure_ascii=False)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _worker_lock(root: Path):
    # OS locks are released when a worker exits, including after interruption.
    with (root / "worker.lock").open("a+b") as file:
        if file.tell() == 0:
            file.write(b"0")
            file.flush()
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _latest_collection(database_url: str, now: datetime) -> tuple[int, datetime, datetime, str | None] | None:
    with closing(_connect(database_url)) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT to_regclass('gorufleet_collection.runs')")
        if cur.fetchone()[0] is None:
            raise CollectionJournalUnavailable()
        cur.execute("""
            SELECT r.run_id, r.finished_at, (step->>'observed_at')::timestamptz,
                   current_setting('neon.branch_id', true), current_database()
            FROM gorufleet_collection.runs AS r
            CROSS JOIN LATERAL jsonb_array_elements(r.steps) AS s(step)
            WHERE r.status IN ('success', 'partial') AND r.finished_at <= %s
              AND step->>'feed' = 'stock' AND step->>'status' = 'success'
              AND step->>'observed_at' IS NOT NULL
            ORDER BY r.run_id DESC LIMIT 1
        """, (now,))
        row = cur.fetchone()
    return (row[0], row[1], row[2], database_target_id(row[3], row[4])) if row else None


def _keep_past_hours(previous: Publication | None, pending: Publication) -> None:
    if previous is None or previous.stock_at.date() != pending.stock_at.date():
        return
    for suffix in (".csv", "_audit.csv"):
        old = previous.forecast_path.with_name(previous.forecast_path.stem + suffix)
        new = pending.forecast_path.with_name(pending.forecast_path.stem + suffix)
        before = pd.read_csv(old, encoding="utf-8-sig")
        after = pd.read_csv(new, encoding="utf-8-sig")
        before = before.loc[before["기준_시간대"].lt(pending.cutoff.hour)]
        pd.concat([before, after], ignore_index=True).to_csv(new, index=False, encoding="utf-8-sig")


def _validate_publication(publication: Publication) -> pd.DataFrame:
    from utils.live_analysis import load_live_analysis

    analysis = load_live_analysis(publication.cutoff, publication=publication)
    if analysis.issue == WAITING_FOR_FORECAST:
        raise ForecastNotConnected()
    if analysis.issue is not None:
        raise ValueError(analysis.issue)
    return analysis.reference_rows


def reuse_forecast(publication, previous):
    from utils.daily_forecast import baseline_folder, forecast_path, read_baseline
    from utils.operations_simulator import load_prediction_data

    day = publication.stock_at.date()
    if previous and previous.stock_at.date() == day and previous.database_target == publication.database_target:
        source = previous.forecast_path
    elif not read_baseline(day, publication.database_target, publication.cutoff).empty:
        source = forecast_path(baseline_folder(day, publication.database_target), day)
    else:
        raise ForecastNotConnected()
    for suffix in (".csv", "_audit.csv"):
        path = source.with_name(source.stem + suffix)
        data = pd.read_csv(path)
        data = data.loc[data["기준_시간대"].ge(publication.stock_at.hour)]
        if suffix == "_audit.csv":
            if "forecast_origin" not in data:
                data["forecast_origin"] = "updated" if previous and source == previous.forecast_path else "baseline"
        data.to_csv(publication.folder / path.name, index=False, encoding="utf-8-sig")
    return load_prediction_data(publication.forecast_path)


def _prepare_publication(publication: Publication, previous: Publication | None, database_url: str, *, stock_only=False, saved_history_only=False) -> None:
    from utils.live_dashboard_data import read_dashboard_weather, read_dashboard_window
    from utils.weather_demand_predictor import run_weather_candidate_prediction

    day = publication.stock_at.date()
    window = read_dashboard_window(database_url, day, day, as_of=publication.cutoff)
    stock = window["stock"]
    if not stock["observed_at"].eq(publication.stock_at).any():
        raise ValueError("수집 실행에 기록된 재고 스냅샷이 없습니다.")
    window["stock"] = stock.loc[stock["observed_at"].le(publication.stock_at)]
    weather = read_dashboard_weather(database_url, day, publication.cutoff)
    if stock_only:
        forecast = reuse_forecast(publication, previous)
    else:
        prediction = run_weather_candidate_prediction(day.isoformat(), as_of=publication.cutoff, output_dir=publication.folder,
                                                      database_url=database_url)
        forecast = prediction.forecast
    latest = stock.loc[stock["observed_at"].eq(publication.stock_at)]
    if not has_contiguous_stock_forecast(forecast, latest, publication.stock_at):
        raise ForecastNotConnected()
    archive = window.get("stock_history", empty_stock_history())
    notes = []
    if not saved_history_only:
        archive, notes = supplement_stock_history(database_url, window["stock"], archive, forecast, publication.stock_at)
    window["stock_history"] = archive
    for name, data in {**window, "observed_weather": weather}.items():
        data.to_csv(publication.folder / f"{name}.csv.gz", index=False)
    _write_json(publication.folder / "stock_history_notes.json", notes)
    _keep_past_hours(previous, publication)
    reference = _validate_publication(publication)
    # Keep the exact bounds and state used at this hour alongside the frozen inputs.
    reference.assign(observed_at=publication.stock_at, as_of=publication.cutoff).to_csv(
        publication.folder / "reference_rows.csv.gz", index=False,
    )


def refresh_once(now: datetime | None = None, *, stock_only=False, predict_every_hours=1, saved_history_only=False) -> dict:
    """Publish locally and persist only missing archive observations to Neon."""
    fixed_clock = now is not None
    now = (now or datetime.now(KST)).astimezone(KST)
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    root = refresh_root()
    root.mkdir(parents=True, exist_ok=True)
    with _worker_lock(root) as locked:
        if not locked:
            return {"status": "busy"}
        context = {"checked_at": now.isoformat()}
        last = read_refresh_status()
        status_path = root / "worker_status.json"
        try:
            database_url = make_conninfo(load_neon_database_url(), connect_timeout=8)
            previous = read_publication()
            record = _latest_collection(database_url, now)
            if record is None:
                status = {"status": "waiting_for_collection"}
            else:
                run_id, cutoff, stock_at, target = record
                cutoff, stock_at = cutoff.astimezone(KST), stock_at.astimezone(KST)
                context.update(run_id=run_id, database_target=target)
                if previous is not None and previous.database_target != target:
                    previous = None
                if not stock_only and predict_every_hours > 1 and stock_at.hour % predict_every_hours:
                    from utils.daily_forecast import read_baseline
                    stock_only = bool(previous and previous.stock_at.date() == stock_at.date()) or not read_baseline(
                        stock_at.date(), target, cutoff,
                    ).empty
                if not current_hour <= stock_at <= cutoff <= now:
                    status = {"status": "waiting_for_current_stock"}
                elif previous and (previous.stock_at > stock_at or
                                   (previous.stock_at == stock_at and (stock_only or not previous.folder.name.startswith("stock-")))):
                    status = {"status": "up_to_date"}
                elif (last.get("status") in {"failed", "waiting_for_matching_forecast"} and last.get("run_id") == run_id
                      and last.get("database_target") == target and last.get("stock_only", False) == stock_only
                      and now - datetime.fromisoformat(last["checked_at"]) < FAILED_RETRY_DELAY):
                    return {**context, "status": "retry_wait", "error_type": last.get("error_type")}
                else:
                    context["stock_only"] = stock_only
                    prefix = "stock" if stock_only else "run"
                    name = f"{prefix}-{target or 'local'}-{run_id}-{cutoff:%Y%m%d%H%M%S%f}"
                    final = root / name
                    _write_json(status_path, {**context, "status": "predicting"})
                    if not final.is_dir():
                        with TemporaryDirectory(prefix=".prediction-", dir=root) as folder:
                            pending = Publication(Path(folder), run_id, cutoff, stock_at, target)
                            _prepare_publication(pending, previous, database_url, stock_only=stock_only,
                                                 saved_history_only=saved_history_only)
                            pending.folder.replace(final)
                    else:
                        _validate_publication(Publication(final, run_id, cutoff, stock_at, target))
                    activated_at = now if fixed_clock else datetime.now(KST)
                    if activated_at >= current_hour + timedelta(hours=1):
                        status = {"status": "waiting_for_current_stock"}
                    else:
                        metadata = {"generation": name, "run_id": run_id, "cutoff": cutoff.isoformat(),
                                    "stock_at": stock_at.isoformat(), "published_at": activated_at.isoformat(),
                                    "database_target": target, "stock_only": stock_only}
                        _write_json(final / "publication.json", metadata)
                        _write_json(root / "active.json", metadata)
                        status = {"status": "published"}
        except CollectionJournalUnavailable:
            status = {"status": "collection_journal_unavailable"}
        except ForecastNotConnected:
            status = {"status": "waiting_for_matching_forecast"}
        except Exception as exc:
            status = {"status": "failed", "error_type": type(exc).__name__}
        result = {**context, **status}
        _write_json(status_path, result)
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish-public", action="store_true", help="Publish the completed analysis to the public data branch.")
    parser.add_argument("--saved-history-only", action="store_true", help="Use saved stock history without calling Seoul or writing to Neon.")
    parser.add_argument("--watch", action="store_true", help="Continue checking for new collection runs.")
    parser.add_argument("--stock-only", action="store_true", help="Reuse saved demand and only update operations.")
    parser.add_argument("--predict-every-hours", type=int, choices=range(1, 25), default=1,
                        help="Run inference on KST hours divisible by N, update operations on each collection.")
    parser.add_argument("--poll-seconds", type=int, default=60)
    args = parser.parse_args()
    if args.poll_seconds < 15:
        parser.error("--poll-seconds must be at least 15")
    while True:
        result = refresh_once(stock_only=args.stock_only, predict_every_hours=args.predict_every_hours,
                              saved_history_only=args.saved_history_only)
        if args.publish_public and result["status"] in {"published", "up_to_date"}:
            from scripts.publish_public_data import publish
            publish()
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if not args.watch:
            raise SystemExit(1 if result["status"] in {"failed", "collection_journal_unavailable"} else 0)
        sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
