"""Hourly collection for Vercel. Each feed keeps its existing storage rules."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from time import monotonic, sleep
from typing import cast

from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from utils.kma_weather import AWS_STATION, HOUR, KST, RainfallLabel, latest_forecast_issue, load_kma_api_key
from utils.live_data_probe import FeedError, PageCountChanged, load_gangseo_ids
from utils.live_operations import (
    _connect, collect_and_save_hour, collect_and_save_stock, database_target_id, load_neon_database_url, load_seoul_api_key,
)
from utils.project_secrets import load_secret
from utils.weather_storage import collect_and_store_forecast, collect_and_store_observation

LOOKBACK = timedelta(days=7)
RECOVERY_LIMIT = 2
PUBLICATION_DELAY = timedelta(minutes=15)
START_BUDGET_SECONDS = 200
PAGE_RETRY_DELAY_SECONDS = 1
LOCK_KEY = "gorufleet:hourly-collection"
SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS gorufleet_collection;
CREATE TABLE IF NOT EXISTS gorufleet_collection.runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_hour timestamptz NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    status text NOT NULL CHECK (status IN ('running', 'success', 'partial', 'failed', 'interrupted')),
    steps jsonb NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX IF NOT EXISTS hourly_runs_hour_idx
    ON gorufleet_collection.runs (run_hour DESC);
CREATE UNIQUE INDEX IF NOT EXISTS hourly_runs_one_success_idx
    ON gorufleet_collection.runs (run_hour) WHERE status = 'success';
"""


def initialize_schedule_database(database_url: str) -> None:
    """Create the automation journal without modifying existing data tables."""
    with closing(_connect(database_url)) as conn, conn.transaction():
        conn.execute(SCHEMA_SQL)


def _recovery_slots(
    recent: list[datetime], covered: set[datetime], steps: list[tuple[datetime, str]], run_hour: datetime,
) -> list[datetime]:
    """Prefer holes never retried, then retry the least recently attempted holes."""
    start = run_hour - LOOKBACK
    attempts = {slot: order for order, (slot, status) in enumerate(steps) if status != "deferred"}
    last = min(recent)
    candidates = (last - offset * HOUR for offset in range(1, (last - start) // HOUR + 1))
    holes = sorted((slot for slot in candidates if slot not in covered), key=lambda slot: attempts.get(slot, -1))
    return recent + holes[:RECOVERY_LIMIT]


def _recent_steps(journal, feed: str, run_hour: datetime) -> list[tuple[datetime, str]]:
    with journal.cursor() as cur:
        cur.execute("""
            SELECT (step->>'target_at')::timestamptz, step->>'status'
            FROM gorufleet_collection.runs AS runs
            CROSS JOIN LATERAL jsonb_array_elements(runs.steps) WITH ORDINALITY AS s(step, seq)
            WHERE runs.run_hour >= %s AND step->>'feed' = %s
              AND step->>'target_at' IS NOT NULL
            ORDER BY runs.run_id, seq
        """, (run_hour - LOOKBACK, feed))
        return cur.fetchall()


def _rent_slots(journal, hour: datetime) -> list[datetime]:
    recent = [hour - offset * HOUR for offset in range(1, 5)]
    with journal.cursor() as cur:
        cur.execute("""
            SELECT (source_date + source_hour * interval '1 hour') AT TIME ZONE 'Asia/Seoul'
            FROM public.collection_slots
            WHERE source_date BETWEEN %s AND %s AND status = 'success'
        """, ((hour - LOOKBACK).date(), hour.date()))
        covered = {row[0] for row in cur.fetchall()}
    steps = _recent_steps(journal, "usage", hour)
    # A failed refresh leaves the previous successful data in Neon. Once the
    # slot leaves the rolling window, its previous success must not hide the failure.
    unresolved = {slot for slot, status in dict(steps).items() if status in {"failed", "deferred"}}
    return _recovery_slots(recent, covered - unresolved, steps, hour)


def _observation_slots(journal, now: datetime, hour: datetime) -> list[datetime]:
    ready = (now - PUBLICATION_DELAY).replace(minute=0, second=0, microsecond=0)
    recent = [ready, ready - HOUR]
    with journal.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT observed_at FROM gorufleet_weather.observations
            WHERE station_id = %s AND observed_at >= %s AND observed_at <= %s
              AND rain_start_at IS NOT NULL AND rain_end_at IS NOT NULL
              AND payload->>'temperature_c' IS NOT NULL AND payload->>'wind_m_s' IS NOT NULL
              AND payload->>'humidity_pct' IS NOT NULL AND payload->'precipitation'->>'value' IS NOT NULL
        """, (AWS_STATION, hour - LOOKBACK, ready))
        covered = {row[0] for row in cur.fetchall()}
    return _recovery_slots(recent, covered, _recent_steps(journal, "aws", hour), hour)


def _current_stock(journal, url: str, hour: datetime) -> dict:
    # A committed snapshot survives a timeout before the journal step is written.
    # A second attempt in the same hour then reuses it.
    with journal.cursor() as cur:
        cur.execute("""
            SELECT observed_at, count(*) FROM public.stock_snapshots
            WHERE observed_at >= %s AND observed_at < %s AND observed_at <= clock_timestamp()
            GROUP BY observed_at ORDER BY observed_at DESC LIMIT 1
        """, (hour, hour + HOUR))
        existing = cur.fetchone()
    observed_at, count = existing or collect_and_save_stock(load_seoul_api_key(), url, load_gangseo_ids())
    return {"status": "success", "observed_at": observed_at.isoformat(), "matched_stations": count,
            "reused": existing is not None}


def _collect_rides(url: str, api_key: str, station_ids: set[str], slot: datetime) -> dict:
    result = collect_and_save_hour(slot.date(), slot.hour, api_key, url, station_ids)
    return {"status": result.status, "attempted_at": result.attempted_at.isoformat(),
            "received_at": result.collected_at.isoformat(),
            "raw_rows": result.raw_rows, "aggregate_rows": len(result.event_rows)}


def _record_step(journal, run_id: int, feed: str, target: datetime | None, result: dict) -> dict:
    step = {
        "feed": feed, "target_at": target.isoformat() if target is not None else None,
        "finished_at": datetime.now(KST).isoformat(), **result,
    }
    journal.execute("UPDATE gorufleet_collection.runs SET steps = steps || %s WHERE run_id = %s",
                    (Jsonb([step]), run_id))
    return step


def _attempt_step(collect, slot: datetime, deadline: float) -> tuple[dict, bool]:
    changes = []
    throttled = False
    for attempt in (1, 2):
        try:
            result = collect(slot)
        except PageCountChanged as exc:
            changes.append({"page_start": exc.page_start, "expected": exc.expected, "reported": exc.reported})
            result = {"status": "failed", "error": str(exc), "error_code": "page_count_changed"}
            if attempt == 1:
                if monotonic() + PAGE_RETRY_DELAY_SECONDS < deadline:
                    sleep(PAGE_RETRY_DELAY_SECONDS)
                    continue
                result["retry_deferred"] = "time_budget"
        except FeedError as exc:
            throttled = exc.rate_limited or exc.retry_after is not None
            result = {"status": "failed", "error": str(exc)}
        except Exception as exc:
            result = {"status": "failed", "error": type(exc).__name__}
        break
    if changes:
        result.update(attempts=attempt, page_count_changes=changes)
    return result, throttled


def _collect_feed(journal, run_id: int, feed: str, make_plan, deadline: float) -> list[dict]:
    try:
        slots, collect = make_plan()
    except WeatherConfigurationError as exc:
        return [_record_step(journal, run_id, feed, None, {"status": "failed", "error": str(exc)})]
    except Exception as exc:
        return [_record_step(journal, run_id, feed, None, {"status": "failed", "error": type(exc).__name__})]

    steps = []
    throttled = False
    for slot in slots:
        if throttled or monotonic() >= deadline:
            result = {"status": "deferred", "error": "api_throttled" if throttled else "time_budget"}
        else:
            result, throttled = _attempt_step(collect, slot, deadline)
        steps.append(_record_step(journal, run_id, feed, slot, result))
    return steps


def _run_feeds(journal, url: str, hour: datetime, now: datetime, run_id: int, deadline: float) -> str:
    def usage_plan():
        key, stations = load_seoul_api_key(), load_gangseo_ids()
        return _rent_slots(journal, hour), lambda slot: _collect_rides(url, key, stations, slot)

    def aws_plan():
        key = load_kma_api_key()
        return _observation_slots(journal, now, hour), lambda slot: collect_and_store_observation(url, key, slot)

    def forecast_plan():
        label = load_secret("KMA_FORECAST_RAINFALL_LABEL")
        if label not in {"start", "end"}:
            raise WeatherConfigurationError("KMA_FORECAST_RAINFALL_LABEL must be start or end")
        key = load_kma_api_key()
        issue = latest_forecast_issue(now, delay=PUBLICATION_DELAY)
        return [hour], lambda slot: {
            "issued_at": issue.isoformat(),
            **collect_and_store_forecast(url, key, issue, slot, hours=24, rainfall_label=cast(RainfallLabel, label)),
        }

    plans = {
        "stock": lambda: ([hour], lambda _: _current_stock(journal, url, hour)),
        "usage": usage_plan,
        "aws": aws_plan,
        "forecast": forecast_plan,
    }
    with ThreadPoolExecutor(max_workers=len(plans)) as executor:
        futures = [executor.submit(_collect_feed, journal, run_id, feed, plan, deadline)
                   for feed, plan in plans.items()]
        steps = [step for future in futures for step in future.result()]
    complete = {"success", "empty"}
    if all(step["status"] in complete for step in steps):
        return "success"
    usable = any(step["status"] in complete or
                 (step["status"] == "partial" and step.get("usable_rows", 0) > 0) for step in steps)
    return "partial" if usable else "failed"


class WeatherConfigurationError(ValueError):
    """The validated KMA rainfall timestamp convention is missing."""


def run_collection(now: datetime | None = None) -> dict:
    """Run at most one collector at a time, including through Neon's pooler."""
    deadline = monotonic() + START_BUDGET_SECONDS
    now = datetime.now(KST) if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("시간대가 포함된 수집 시각을 지정하세요.")
    now = now.astimezone(KST)
    hour = now.replace(minute=0, second=0, microsecond=0)
    url = make_conninfo(load_neon_database_url(), connect_timeout=8)
    with closing(_connect(url)) as gate, gate.transaction():
        # Transaction-scoped locks pin the backend for transaction pooling.
        gate.execute("SET LOCAL idle_in_transaction_session_timeout = '0'")
        acquired = gate.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (LOCK_KEY,),
        ).fetchone()[0]
        if not acquired:
            return {"status": "overlap", "run_hour": hour.isoformat()}

        # Keep journal commits independent of the connection holding the lock.
        with closing(_connect(url)) as journal:
            journal.autocommit = True
            journal.execute("""
                UPDATE gorufleet_collection.runs SET status = 'interrupted', finished_at = clock_timestamp()
                WHERE status = 'running'
            """)
            if journal.execute("""
                SELECT 1 FROM gorufleet_collection.runs WHERE run_hour = %s AND status = 'success'
            """, (hour,)).fetchone():
                return {"status": "duplicate", "run_hour": hour.isoformat()}
            run_id = journal.execute("""
                INSERT INTO gorufleet_collection.runs (run_hour, status)
                VALUES (%s, 'running') RETURNING run_id
            """, (hour,)).fetchone()[0]
            status = _run_feeds(journal, url, hour, now, run_id, deadline)
            finished_at, steps, branch, database = journal.execute("""
                UPDATE gorufleet_collection.runs SET status = %s, finished_at = clock_timestamp()
                WHERE run_id = %s RETURNING finished_at, steps, current_setting('neon.branch_id', true), current_database()
            """, (status, run_id)).fetchone()
    return {"status": status, "run_id": run_id, "run_hour": hour.isoformat(),
            "finished_at": finished_at.isoformat(), "steps": steps, "database_target": database_target_id(branch, database)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init-db"])
    parser.parse_args()
    initialize_schedule_database(load_neon_database_url())
    print("자동 수집 기록 테이블 준비 완료")


if __name__ == "__main__":
    main()
