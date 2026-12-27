"""Read the dashboard's event coverage and stock history from existing Neon tables."""
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from utils import operations_simulator
from utils.live_data_probe import KST
from utils.live_inventory import BOUNDS, DEMAND, KEYS
from utils.live_operations import _connect
from utils.live_stock_history import empty_stock_history, read_stock_history
from utils.operations_simulator import HISTORY_DAYS


def read_dashboard_window(database_url: str, start: date, end: date, *, as_of=None) -> dict[str, pd.DataFrame]:
    with closing(_connect(database_url)) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute(
            """
            SELECT source_date, source_hour, status, last_success_at
            FROM public.collection_slots
            WHERE source_date BETWEEN %s AND %s AND status IN ('success', 'empty')
              AND last_success_at <= COALESCE(%s::timestamptz, 'infinity')
            """, (start, end, as_of),
        )
        slots = pd.DataFrame(cur.fetchall(), columns=["day", "hour", "status", "updated_at"])
        cur.execute(
            """
            SELECT e.event_date, e.event_hour, e.station_id,
                SUM(e.event_count) FILTER (WHERE e.event_type = 'rent'),
                SUM(e.event_count) FILTER (WHERE e.event_type = 'return'),
                MAX(s.last_success_at)
            FROM public.slot_events AS e
            JOIN public.collection_slots AS s USING (source_date, source_hour)
            WHERE e.event_date BETWEEN %s AND %s AND s.status = 'success'
              AND s.last_success_at <= COALESCE(%s::timestamptz, 'infinity')
            GROUP BY e.event_date, e.event_hour, e.station_id
            """, (start, end, as_of),
        )
        events = pd.DataFrame(
            cur.fetchall(), columns=["day", "hour", "station_id", "rent", "return", "updated_at"]
        )

        cur.execute("SELECT to_regclass('public.stock_snapshots')")
        stock_rows = []
        if cur.fetchone()[0] is not None:
            cur.execute(
                """
                SELECT observed_at, station_id, bike_count
                FROM public.stock_snapshots
                WHERE observed_at >= (%s::date::timestamp AT TIME ZONE 'Asia/Seoul')
                  AND observed_at < (%s::date::timestamp AT TIME ZONE 'Asia/Seoul')
                  AND observed_at <= COALESCE(%s::timestamptz, 'infinity')
                ORDER BY observed_at
                """, (start - timedelta(days=HISTORY_DAYS), end + timedelta(days=1), as_of),
            )
            stock_rows = cur.fetchall()
        archive = read_stock_history(
            cur, pd.Timestamp(start - timedelta(days=HISTORY_DAYS), tz=KST),
            pd.Timestamp(end + timedelta(days=1), tz=KST),
        )

    stock = pd.DataFrame(stock_rows, columns=["observed_at", "station_id", "bike_count"])
    for frame in (slots, events):
        frame["day"] = pd.to_datetime(frame["day"]).dt.date
    stock["observed_at"] = pd.to_datetime(stock["observed_at"], utc=True).dt.tz_convert("Asia/Seoul")
    return {"slots": slots, "events": events, "stock": stock, "stock_history": archive}


def read_dashboard_weather(database_url: str, day: date, now) -> pd.DataFrame:
    """Read Gangseo AWS revisions that were available by the dashboard refresh."""
    from utils.kma_weather import AWS_STATION

    with closing(_connect(database_url)) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT to_regclass('gorufleet_weather.observations')")
        if cur.fetchone()[0] is None:
            return pd.DataFrame(columns=["observed_at", "received_at", "rain_start_at", "기온", "강수량", "풍속", "습도"])
        cur.execute(
            """
            SELECT DISTINCT ON (observed_at) observed_at, received_at, rain_start_at,
                payload ->> 'temperature_c', payload #>> '{precipitation,value}',
                payload ->> 'wind_m_s', payload ->> 'humidity_pct'
            FROM gorufleet_weather.observations
            WHERE station_id = %s AND received_at <= %s AND recorded_at <= %s
                AND observed_at >= (%s::date::timestamp AT TIME ZONE 'Asia/Seoul')
                AND observed_at <= (%s::date::timestamp AT TIME ZONE 'Asia/Seoul')
            ORDER BY observed_at, received_at DESC, recorded_at DESC
            """, (AWS_STATION, now, now, day, day + timedelta(days=1)),
        )
        data = pd.DataFrame(cur.fetchall(), columns=["observed_at", "received_at", "rain_start_at", "기온", "강수량", "풍속", "습도"])
    for column in ("observed_at", "received_at", "rain_start_at"):
        data[column] = pd.to_datetime(data[column], utc=True).dt.tz_convert("Asia/Seoul")
    for column in ("기온", "강수량", "풍속", "습도"):
        data[column] = pd.to_numeric(data[column], errors="coerce")
    return data


def load_day_files(
    day: pd.Timestamp, *, prediction_path: str | Path | None = None, use_saved_bounds: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list[str]]:
    """Read daily forecasts, policy bounds and stock history for the dashboard or a notebook."""
    token = day.strftime("%Y%m%d")
    prediction = pd.DataFrame(columns=["기준_날짜", *KEYS, *DEMAND])
    bounds = pd.DataFrame(columns=KEYS + BOUNDS)
    history = pd.DataFrame({
        "정류소_ID": pd.Series(dtype="string"), "현재재고": pd.Series(dtype="int64"),
        "기준시각": pd.Series(dtype="datetime64[ns]"),
    })
    warnings = []
    bounds_path = operations_simulator.OPERATIONS_DIR / f"operations_result_{token}.csv"
    history_path = operations_simulator.build_history_path(day)
    try:
        if prediction_path is not None:
            data = operations_simulator.load_prediction_data(prediction_path)
        else:
            path = operations_simulator.PREDICTION_DIR / f"demand_forecast_{token}.csv"
            data = operations_simulator.load_prediction_data(path) if path.is_file() else prediction
        data = data[data["기준_날짜"].eq(day)]
        if data[DEMAND].isin([float("inf")]).any().any():
            raise ValueError("예측에 무한대 값이 있습니다.")
        prediction = data
    except (OSError, ValueError):
        warnings.append("이 날짜의 수요 예측 파일을 읽거나 검증하지 못했습니다.")
    try:
        if use_saved_bounds and bounds_path.is_file():
            data = pd.read_csv(bounds_path, encoding="utf-8-sig", dtype={"대여소_ID": "string"})
            bounds = data.loc[pd.to_datetime(data["기준_날짜"]).eq(day), KEYS + BOUNDS].copy()
            for column in ["기준_시간대", *BOUNDS]:
                bounds[column] = pd.to_numeric(bounds[column], errors="coerce")
            bounds = bounds[
                bounds["하한재고"].ge(0) & bounds["상한재고"].ge(bounds["하한재고"])
                & bounds["상한재고"].lt(float("inf"))
            ]
            if bounds.duplicated(KEYS).any():
                raise ValueError("중복 재고 범위")
    except (OSError, ValueError, KeyError):
        warnings.append("이 날짜의 적정 재고 범위 파일을 읽거나 검증하지 못했습니다.")
        bounds = pd.DataFrame(columns=KEYS + BOUNDS)
    try:
        if history_path.is_file():
            history = operations_simulator.load_inventory_history(history_path)
    except (OSError, ValueError, KeyError):
        warnings.append("이 날짜의 00시·과거 재고 이력 파일을 읽지 못했습니다.")
    return prediction, bounds, history, warnings


def day_inventory(
    stock: pd.DataFrame, day: pd.Timestamp, history: pd.DataFrame, archive: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.Timestamp, pd.DataFrame, pd.DataFrame]:
    """Select a single latest snapshot for the local day and keep 00:00 stock separate."""
    # Work in Seoul wall-clock time for compatibility with the 1.0 history CSV.
    local_time = stock["observed_at"].dt.tz_convert("Asia/Seoul")
    live_history = stock.assign(observed_at=local_time, 기준시각=local_time.dt.tz_localize(None)).rename(
        columns={"station_id": "정류소_ID", "bike_count": "현재재고"}
    )
    day_rows = live_history[live_history["기준시각"].dt.normalize().eq(day)]
    observed_at = day_rows["observed_at"].max()
    latest = day_rows.loc[day_rows["observed_at"].eq(observed_at), ["정류소_ID", "현재재고"]]
    archive = empty_stock_history() if archive is None else archive
    backup = archive.assign(기준시각=archive["observed_at"].dt.tz_localize(None)).rename(
        columns={"station_id": "정류소_ID", "bike_count": "현재재고"},
    )
    columns = ["정류소_ID", "현재재고", "기준시각"]
    sources = [frame[columns].sort_values("기준시각", ascending=False)
               for frame in (live_history, backup, history) if not frame.empty]
    combined = pd.concat(sources, ignore_index=True) if sources else history[columns].copy()
    midnight = combined.loc[combined["기준시각"].eq(day), ["정류소_ID", "현재재고"]].drop_duplicates("정류소_ID")
    hour = combined["기준시각"].dt.floor("h")
    keep = ~pd.MultiIndex.from_arrays([combined["정류소_ID"], hour]).duplicated()
    rename = {"정류소_ID": "station_id", "현재재고": "bike_count"}
    return latest.rename(columns=rename), observed_at, midnight.rename(columns=rename), combined.loc[keep]
