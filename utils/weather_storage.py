"""Explicit Neon persistence for KMA weather with append-only revisions."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Callable

from psycopg.types.json import Jsonb

from utils.kma_weather import (
    AWS_STATION, FORECAST_GRID, RainfallLabel, WeatherError, WeatherHour,
    fetch_aws_hour, fetch_forecast, kst_hour,
)
from utils.live_operations import _connect


WEATHER_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS gorufleet_weather;

CREATE TABLE IF NOT EXISTS gorufleet_weather.observations (
    station_id integer NOT NULL,
    observed_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL CHECK (received_at >= observed_at),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rain_start_at timestamptz,
    rain_end_at timestamptz,
    payload jsonb NOT NULL,
    PRIMARY KEY (station_id, observed_at, received_at),
    CHECK ((rain_start_at IS NULL AND rain_end_at IS NULL) OR
           (rain_start_at IS NOT NULL AND rain_end_at IS NOT NULL AND
            rain_end_at = observed_at AND rain_end_at - rain_start_at = interval '1 hour'))
);

CREATE TABLE IF NOT EXISTS gorufleet_weather.forecasts (
    nx integer NOT NULL,
    ny integer NOT NULL,
    issued_at timestamptz NOT NULL,
    target_at timestamptz NOT NULL CHECK (target_at >= issued_at),
    received_at timestamptz NOT NULL CHECK (received_at >= issued_at),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rain_start_at timestamptz,
    rain_end_at timestamptz,
    payload jsonb NOT NULL,
    PRIMARY KEY (nx, ny, issued_at, target_at, received_at),
    CHECK ((rain_start_at IS NULL AND rain_end_at IS NULL) OR
           (rain_start_at IS NOT NULL AND rain_end_at IS NOT NULL AND
            rain_start_at = target_at AND rain_end_at - rain_start_at = interval '1 hour'))
);
CREATE INDEX IF NOT EXISTS weather_forecasts_target_idx
    ON gorufleet_weather.forecasts (nx, ny, target_at, issued_at DESC, received_at DESC);

CREATE TABLE IF NOT EXISTS gorufleet_weather.collection_runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL CHECK (source IN ('aws', 'forecast')),
    request jsonb NOT NULL,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    received_at timestamptz,
    status text NOT NULL CHECK (status IN ('success', 'partial', 'failed')),
    received_rows integer NOT NULL,
    complete_rows integer NOT NULL,
    inserted_rows integer NOT NULL,
    error text
);
"""

_TABLE_KEYS = {
    "aws": ("observations", ("station_id", "observed_at")),
    "forecast": ("forecasts", ("nx", "ny", "issued_at", "target_at")),
}


def initialize_weather_database(database_url: str) -> None:
    """Create only the new weather schema and tables, on explicit invocation."""
    with closing(_connect(database_url)) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("gorufleet_weather:init",))
        cur.execute(WEATHER_SCHEMA_SQL)


def _insert_weather_hour(cur, source: str, row: WeatherHour) -> int:
    if row.received_at is None:
        raise ValueError("실제 API 수신 시각이 있는 행만 저장할 수 있습니다.")
    table, columns = _TABLE_KEYS[source]
    if source == "aws":
        if row.station_id is None:
            raise ValueError("AWS 관측 지점번호가 필요합니다.")
        key = (row.station_id, row.target_at)
    else:
        if row.grid is None or row.issued_at is None:
            raise ValueError("예보 격자와 발표 시각이 필요합니다.")
        key = (*row.grid, row.issued_at, row.target_at)
    payload = Jsonb({
        "temperature_c": row.temperature_c, "wind_m_s": row.wind_m_s, "humidity_pct": row.humidity_pct,
        "precipitation": asdict(row.precipitation), "snowfall": asdict(row.snowfall) if row.snowfall else None,
        "precipitation_probability": row.precipitation_probability, "precipitation_type": row.precipitation_type,
        "quality": row.quality, "raw": row.raw,
    })
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(key))
    condition = " AND ".join(f"{column} = %s" for column in columns)
    # Compare with the closest earlier version. Identical repeats preserve the
    # original receipt time; changed or reverted content appends a new version.
    cur.execute(f"""
        INSERT INTO gorufleet_weather.{table}
            ({names}, received_at, rain_start_at, rain_end_at, payload)
        SELECT {placeholders}, %s, %s, %s, %s
        WHERE (jsonb_build_array(%s::jsonb, %s::timestamptz, %s::timestamptz)) IS DISTINCT FROM (
            SELECT jsonb_build_array(payload, rain_start_at, rain_end_at)
            FROM gorufleet_weather.{table}
            WHERE {condition} AND received_at <= %s
            ORDER BY received_at DESC LIMIT 1
        )
        ON CONFLICT DO NOTHING
    """, (
        *key, row.received_at, row.rain_start_at, row.rain_end_at, payload,
        payload, row.rain_start_at, row.rain_end_at, *key, row.received_at,
    ))
    return cur.rowcount


def _store_run(database_url: str, source: str, request: dict, started_at: datetime,
               rows: list[WeatherHour], error: str | None) -> dict:
    if not rows and error is None:
        error = "no_weather_rows"
    complete_count = sum(row.complete for row in rows)
    status = "failed" if error else "success" if complete_count == len(rows) else "partial"
    received = max((row.received_at for row in rows if row.received_at is not None), default=None)
    request_data = {key: value.isoformat() if isinstance(value, datetime) else value for key, value in request.items()}
    with closing(_connect(database_url)) as conn, conn.transaction(), conn.cursor() as cur:
        if rows and not error:
            # Serialize overlapping windows of the same forecast issuance or AWS hour.
            scope = (f"aws:{rows[0].station_id}:{rows[0].target_at.isoformat()}" if source == "aws"
                     else f"forecast:{rows[0].grid}:{rows[0].issued_at.isoformat()}")
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("gorufleet_weather:" + scope,))
        inserted = sum(_insert_weather_hour(cur, source, row) for row in rows) if not error else 0
        cur.execute("""
            INSERT INTO gorufleet_weather.collection_runs
                (source, request, started_at, finished_at, received_at, status,
                 received_rows, complete_rows, inserted_rows, error)
            VALUES (%s, %s, %s, clock_timestamp(), %s, %s, %s, %s, %s, %s)
        """, (source, Jsonb(request_data), started_at, received, status,
              len(rows), complete_count, inserted, error))
    return {
        "status": status, "received_at": received.isoformat() if received else None,
        "received_rows": len(rows), "complete_rows": complete_count,
        "usable_rows": sum(row.usable for row in rows),
        "quality_counts": dict(Counter(issue for row in rows for issue in row.quality)),
        "inserted_rows": inserted, "error": error,
    }


def _collect_and_store(
    database_url: str, source: str, request: dict, fetch: Callable[[], list[WeatherHour]],
) -> dict:
    started_at = datetime.now(timezone.utc)
    rows: list[WeatherHour] = []
    try:
        rows = fetch()
        return _store_run(database_url, source, request, started_at, rows, None)
    except WeatherError as exc:
        error = str(exc)
    except Exception as exc:
        # Driver errors can contain connection details. A subsequent run may retry.
        error = f"기상 수집 또는 저장 실패 ({type(exc).__name__})"
    try:
        return _store_run(database_url, source, request, started_at, rows, error)
    except Exception:
        return {"status": "failed", "error": error, "failure_log_saved": False}


def collect_and_store_observation(
    database_url: str, api_key: str, observed_at: datetime, *, station_id: int = AWS_STATION,
) -> dict:
    observed_at = kst_hour(observed_at)
    return _collect_and_store(
        database_url, "aws", {"station_id": station_id, "observed_at": observed_at},
        lambda: [fetch_aws_hour(api_key, observed_at, station_id=station_id)],
    )


def collect_and_store_forecast(
    database_url: str, api_key: str, issued_at: datetime, target_start: datetime, *,
    hours: int = 24, rainfall_label: RainfallLabel, grid: tuple[int, int] = FORECAST_GRID,
) -> dict:
    issued_at, target_start = kst_hour(issued_at), kst_hour(target_start)
    return _collect_and_store(
        database_url, "forecast",
        {"grid": grid, "issued_at": issued_at, "target_start": target_start,
         "hours": hours, "rainfall_label": rainfall_label},
        lambda: fetch_forecast(
            api_key, issued_at, target_start, hours=hours, rainfall_label=rainfall_label, grid=grid,
        ),
    )
