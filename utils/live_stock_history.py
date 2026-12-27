"""Backfill policy-relevant hourly stock gaps without modifying live observations."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta

import pandas as pd
from psycopg.types.json import Jsonb

from utils.live_data_probe import FeedError, KST, fetch_bike_stock_snapshot, load_gangseo_ids
from utils.live_operations import LiveOperationsError, _connect, load_seoul_api_key
from utils.operations_simulator import HISTORY_DAYS

MAX_BACKFILL_SLOTS = 8
STOCK_COLUMNS = ["observed_at", "station_id", "bike_count"]
RETRY_DELAY = {"empty": timedelta(hours=3), "failed": timedelta(hours=1)}


def empty_stock_history() -> pd.DataFrame:
    return pd.DataFrame({
        "observed_at": pd.Series(dtype="datetime64[ns, Asia/Seoul]"),
        "station_id": pd.Series(dtype="str"),
        "bike_count": pd.Series(dtype="int64"),
    })


def _schema_exists(cur) -> bool:
    cur.execute("SELECT to_regclass('public.stock_history_slots')")
    return cur.fetchone()[0] is not None


def read_stock_history(cur, start, end) -> pd.DataFrame:
    """Read archive observations separately from actual bikeList snapshots."""
    if not _schema_exists(cur):
        return empty_stock_history()
    cur.execute("""
        SELECT h.observed_at, entry.key, entry.value::integer
        FROM public.stock_history_slots AS h
        CROSS JOIN LATERAL jsonb_each_text(h.stocks) AS entry
        WHERE h.observed_at >= %s AND h.observed_at < %s AND h.status = 'success'
        ORDER BY h.observed_at, entry.key
    """, (start, end))
    frame = pd.DataFrame(cur.fetchall(), columns=STOCK_COLUMNS)
    frame["observed_at"] = pd.to_datetime(frame["observed_at"], utc=True).dt.tz_convert("Asia/Seoul")
    return frame


def _initialize_history(cur) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('gorufleet:stock-history:init', 0))")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.stock_history_slots (
            observed_at timestamptz PRIMARY KEY,
            attempted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            status text NOT NULL CHECK (status IN ('success', 'empty', 'failed')),
            stocks jsonb NOT NULL DEFAULT '{}'::jsonb,
            error text
        )
    """)


def _missing_slots(stock, archive, prediction, stock_at: datetime, now: datetime) -> list[datetime]:
    day = pd.Timestamp(stock_at.astimezone(KST)).normalize()
    targets = set(stock.loc[stock["observed_at"].eq(stock_at), "station_id"])
    current = prediction.loc[prediction["대여소_ID"].isin(targets) &
                             prediction["기준_시간대"].ge(stock_at.astimezone(KST).hour)]
    if current.empty:
        return []
    needed = current.groupby("기준_시간대")["대여소_ID"].agg(set).to_dict()
    seen = defaultdict(set)
    prior_by_hour = defaultdict(set)
    previous_start = day - pd.Timedelta(days=HISTORY_DAYS)
    sources = (stock,) if archive.empty else (stock, archive)
    for frame in sources:
        for observed_at, station_id in frame[["observed_at", "station_id"]].itertuples(index=False, name=None):
            slot = observed_at.tz_convert(KST).floor("h")
            seen[slot].add(station_id)
            if previous_start <= slot < day:
                prior_by_hour[slot.hour].add(station_id)

    priority = []
    regular = []
    available_from = pd.Timestamp(now).tz_convert(KST).normalize() - pd.Timedelta(days=HISTORY_DAYS)
    for hour, stations in sorted(needed.items()):
        gaps = []
        for days in range(1, HISTORY_DAYS + 1):
            slot = day - pd.Timedelta(days=days) + pd.Timedelta(hours=int(hour))
            if slot >= available_from and stations - seen[slot]:
                gaps.append(slot)
        if gaps and stations - prior_by_hour[hour]:
            priority.append(gaps[0])
            gaps = gaps[1:]
        regular.extend(gaps)
    # Midnight opening uses an exact observation, not a reading at :15.
    exact_midnight = set(stock.loc[stock["observed_at"].eq(day), "station_id"])
    if not archive.empty:
        exact_midnight.update(archive.loc[archive["observed_at"].eq(day), "station_id"])
    if available_from <= day < pd.Timestamp(now).floor("h") and set(current["대여소_ID"]) - exact_midnight:
        priority.append(day)
    return [slot.to_pydatetime() for slot in [*priority, *sorted(regular, reverse=True)]]


def _fetch_and_store_slot(conn, api_key, targets, slot, now) -> str:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SET LOCAL idle_in_transaction_session_timeout = '0'")
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"gorufleet:stock-history:{slot.isoformat()}",))
        if not cur.fetchone()[0]:
            return "skipped"
        cur.execute("SELECT status, attempted_at FROM public.stock_history_slots WHERE observed_at = %s", (slot,))
        prior = cur.fetchone()
        if prior and (prior[0] == "success" or now - prior[1] < RETRY_DELAY[prior[0]]):
            return "skipped"
        error, stocks, throttled = None, {}, False
        try:
            stocks = fetch_bike_stock_snapshot(api_key, targets, history_at=slot).stocks
            status = "success" if stocks else "empty"
        except FeedError as exc:
            status, error = "failed", str(exc)
            throttled = exc.rate_limited or exc.retry_after is not None
        cur.execute("""
            INSERT INTO public.stock_history_slots (observed_at, status, stocks, error) VALUES (%s, %s, %s, %s)
            ON CONFLICT (observed_at) DO UPDATE SET attempted_at = clock_timestamp(),
                status = EXCLUDED.status, stocks = EXCLUDED.stocks, error = EXCLUDED.error
            WHERE public.stock_history_slots.status <> 'success'
        """, (slot, status, Jsonb(stocks), error))
    return "throttled" if throttled else status


def supplement_stock_history(database_url, stock, archive, prediction, stock_at, *, now=None):
    """Use new archive data only for missing policy hours and keep all previous successes."""
    if pd.isna(stock_at):
        return archive, []
    now = now or datetime.now(KST)
    candidates = _missing_slots(stock, archive, prediction, stock_at, now)
    if not candidates:
        return archive, []
    try:
        key = load_seoul_api_key()
    except LiveOperationsError:
        return archive, ["과거 재고 보완을 위해 SEOUL_OPENAPI_KEY 설정을 확인해 주세요."]

    counts = defaultdict(int)
    try:
        targets = load_gangseo_ids()
        with closing(_connect(database_url)) as conn:
            conn.autocommit = True
            with conn.transaction(), conn.cursor() as cur:
                if not _schema_exists(cur):
                    _initialize_history(cur)
                cur.execute("""
                    SELECT observed_at, status, attempted_at FROM public.stock_history_slots
                    WHERE observed_at = ANY(%s::timestamptz[])
                """, (candidates,))
                skip = {slot for slot, status, attempted in cur.fetchall()
                        if status == "success" or now - attempted < RETRY_DELAY[status]}
            for slot in candidates:
                if slot in skip:
                    continue
                outcome = _fetch_and_store_slot(conn, key, targets, slot, now)
                if outcome != "skipped":
                    counts[outcome] += 1
                if outcome == "throttled" or sum(counts.values()) >= MAX_BACKFILL_SLOTS:
                    break
            start = pd.Timestamp(stock_at).tz_convert(KST).normalize()
            with conn.cursor() as cur:
                archive = read_stock_history(cur, start - pd.Timedelta(days=HISTORY_DAYS),
                                             start + pd.Timedelta(hours=1))
    except Exception as exc:
        return archive, [f"과거 재고 보완 실패 ({type(exc).__name__})"]
    notes = []
    if counts:
        notes.append(f"과거 재고 보완 · 저장 {counts['success']}시간 · 미제공 {counts['empty']}시간")
    if counts["failed"] or counts["throttled"]:
        notes.append(f"과거 재고 보완 {counts['failed'] + counts['throttled']}시간 실패 · 다음 수집 주기에서 재시도")
    return archive, notes
