"""Read and align point-in-time inputs for weather-enhanced demand prediction."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

import pandas as pd

from utils.kma_weather import FORECAST_GRID, HOUR, WeatherHour
from utils.live_operations import _connect
from utils.live_training_data import eligible_training_dates
from utils.weather_demand_experiment import LAG_HOURS, WEATHER_LIMITS


@dataclass(frozen=True)
class ForecastInput:
    target: datetime
    issued: datetime
    received: datetime
    rain_start: datetime | None
    rain_end: datetime | None
    values: tuple
    source: str
    recorded: datetime | None = None
    probability: float | None = None

    @classmethod
    def from_api(cls, row: WeatherHour) -> ForecastInput:
        return cls(
            row.target_at, row.issued_at, row.received_at, row.rain_start_at, row.rain_end_at,
            (row.temperature_c, row.precipitation.value, row.wind_m_s, row.humidity_pct), "kma_api", probability=row.precipitation_probability,
        )

    def usable(self) -> bool:
        return (
            self.rain_start == self.target and self.rain_end == self.target + HOUR
            and all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                and isfinite(value) and low <= value <= high
                for value, (low, high) in zip(self.values, WEATHER_LIMITS.values(), strict=True)
            )
        )


def read_stored_forecasts(database_url: str, targets: list[datetime], as_of: datetime, *,
                          before_hour_end: bool = False) -> list[ForecastInput]:
    with closing(_connect(database_url)) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(
            """
            SELECT DISTINCT ON (target_at, issued_at) target_at, issued_at, received_at,
                    recorded_at, rain_start_at, rain_end_at, payload
            FROM gorufleet_weather.forecasts
            WHERE (nx, ny) = (%s, %s) AND target_at = ANY(%s::timestamptz[])
                AND issued_at <= %s AND received_at <= %s AND recorded_at <= %s
                AND (NOT %s OR GREATEST(received_at, recorded_at) < target_at + interval '1 hour')
            ORDER BY target_at, issued_at, received_at DESC, recorded_at DESC
            """, (*FORECAST_GRID, targets, as_of, as_of, as_of, before_hour_end),
        )
        return [
            ForecastInput(target, issued, received, start, end, (
                payload.get("temperature_c"), (payload.get("precipitation") or {}).get("value"),
                payload.get("wind_m_s"), payload.get("humidity_pct"),
            ), "neon_forecast", recorded, payload.get("precipitation_probability"))
            for target, issued, received, recorded, start, end, payload in cur.fetchall()
        ]


def select_forecasts(rows: list[ForecastInput], targets: list[datetime], as_of: datetime) -> dict[datetime, list[ForecastInput]]:
    """Keep the latest visible revision of each cycle, then rank cycles newest first."""
    latest = {}
    allowed = set(targets)
    for row in rows:
        if (
            row.target not in allowed or row.issued is None or row.received is None
            or not row.issued <= row.received <= as_of or row.issued > row.target
            or (row.recorded is not None and row.recorded > as_of)
        ):
            continue
        key = row.target, row.issued
        if key not in latest or row.received >= latest[key].received:
            latest[key] = row
    ranked = {}
    for row in sorted(latest.values(), key=lambda item: item.issued, reverse=True):
        ranked.setdefault(row.target, []).append(row)
    return ranked


def lag_source_dates(targets: list[datetime]) -> list:
    return sorted({(target - HOUR * hours).date() for target in targets for hours in LAG_HOURS})


def read_recent_usage(database_url: str, targets: list[datetime], as_of: datetime) -> tuple[pd.DataFrame, list]:
    days = lag_source_dates(targets)
    source_days = sorted(set(days) | {day - HOUR * 24 for day in days})
    with closing(_connect(database_url)) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute(
            """
            SELECT source_date, source_hour, status, last_success_at
            FROM public.collection_slots
            WHERE source_date = ANY(%s::date[]) AND last_success_at <= %s
                AND ((source_date + (source_hour + 1) * interval '1 hour') AT TIME ZONE 'Asia/Seoul') <= %s
            """, (source_days, as_of, as_of),
        )
        slots = pd.DataFrame(cur.fetchall(), columns=["source_date", "source_hour", "status", "last_success_at"])
        cur.execute(
            """
            SELECT e.event_date, e.event_hour, e.station_id, e.event_type, SUM(e.event_count)
            FROM public.slot_events AS e
            JOIN public.collection_slots AS s USING (source_date, source_hour)
            WHERE e.event_date = ANY(%s::date[]) AND e.source_date BETWEEN e.event_date - 1 AND e.event_date
                AND s.status = 'success' AND s.last_success_at <= %s
                AND ((s.source_date + (s.source_hour + 1) * interval '1 hour') AT TIME ZONE 'Asia/Seoul') <= %s
            GROUP BY e.event_date, e.event_hour, e.station_id, e.event_type
            """, (days, as_of, as_of),
        )
        return slots, cur.fetchall()


def usage_features(
    grid: pd.DataFrame, slots: pd.DataFrame, events: list, as_of: datetime,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Use the training coverage rule, with -1 only when coverage cannot be verified."""
    target_days = lag_source_dates(grid["target_at"].unique().tolist())
    if slots.empty:
        covered = set()
    else:
        receipts = pd.to_datetime(slots["last_success_at"], utc=True)
        visible = slots.loc[receipts.le(as_of)]
        observed, _ = eligible_training_dates(visible, target_days[0], target_days[-1], return_lookback_days=1)
        covered = set(observed)
    counts = {(day, hour, station, kind): int(value) for day, hour, station, kind, value in events}
    features, reasons = pd.DataFrame(index=grid.index), pd.DataFrame(index=grid.index)
    for offset in LAG_HOURS:
        lag = grid["target_at"] - HOUR * offset
        closed = (lag + HOUR).le(as_of)
        complete = closed & lag.dt.date.isin(covered)
        reasons[f"lag_{offset}h_status"] = "available"
        reasons.loc[~closed, f"lag_{offset}h_status"] = "hour_not_closed"
        reasons.loc[closed & ~complete, f"lag_{offset}h_status"] = "source_days_incomplete"
        for target, event in (("대여", "rent"), ("반납", "return")):
            features[f"{target}_lag_{offset}h"] = [
                counts.get((time.date(), time.hour, station, event), 0) if valid else -1
                for time, station, valid in zip(lag, grid["대여소_ID"], complete, strict=True)
            ]
    return features, reasons
