"""Collect, persist, and read GoruFleet 2.0 live operating data.

The Seoul API is queried by source hour for ride records and as a complete
snapshot for current stock. Only Gangseo station events are persisted. A
failed response makes no database change; a confirmed API-empty response is
stored separately and cannot replace an earlier non-empty successful aggregate.

Examples (from the project root)::

    python -m utils.live_operations init-db
    python -m utils.live_operations collect-hour --date 2026-12-17 --hour 23
    python -m utils.live_operations collect-day --date 2026-12-17
    python -m utils.live_operations backfill-training-window --end-date 2026-12-17 --days 90
    python -m utils.live_operations collect-stock

``SEOUL_OPENAPI_KEY`` and ``NEON_DATABASE_URL`` are read from environment
variables (or Streamlit secrets).  They are never printed.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite
from pathlib import Path
from random import uniform
from threading import Event, Lock
from time import monotonic
from typing import Callable, Iterable

from utils.live_data_probe import (
    BIKE_LIST_MAX_PAGES, FeedError, fetch_all, fetch_bike_stock_snapshot, load_gangseo_ids, request_json,
)
from utils.project_secrets import load_secret


UTC = timezone.utc
EVENT_TYPES = {"대여": "rent", "반납": "return"}
DEFAULT_BACKFILL_WORKERS = 3
BACKFILL_RETRIES = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS public.collection_slots (
    source_date DATE NOT NULL,
    source_hour SMALLINT NOT NULL CHECK (source_hour BETWEEN 0 AND 23),
    status TEXT NOT NULL CHECK (status IN ('success')),
    attempted_at TIMESTAMPTZ NOT NULL,
    last_success_at TIMESTAMPTZ NOT NULL,
    raw_rows INTEGER NOT NULL CHECK (raw_rows >= 0),
    counted_with_missing_id INTEGER,
    PRIMARY KEY (source_date, source_hour)
);

CREATE TABLE IF NOT EXISTS public.slot_events (
    source_date DATE NOT NULL,
    source_hour SMALLINT NOT NULL CHECK (source_hour BETWEEN 0 AND 23),
    event_date DATE NOT NULL,
    event_hour SMALLINT NOT NULL CHECK (event_hour BETWEEN 0 AND 23),
    station_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('rent', 'return')),
    event_count INTEGER NOT NULL CHECK (event_count >= 0),
    PRIMARY KEY (
        source_date, source_hour, event_date, event_hour, station_id, event_type
    )
);
CREATE INDEX IF NOT EXISTS slot_events_event_time_idx
    ON public.slot_events (event_date, event_hour, station_id);

-- One row per matched station in each complete bikeList observation.  The
-- absence of a station from a snapshot remains "unconfirmed", not zero bikes.
CREATE TABLE IF NOT EXISTS public.stock_snapshots (
    observed_at TIMESTAMPTZ NOT NULL,
    station_id TEXT NOT NULL,
    bike_count INTEGER NOT NULL CHECK (bike_count >= 0),
    PRIMARY KEY (observed_at, station_id)
);
CREATE INDEX IF NOT EXISTS stock_snapshots_latest_idx
    ON public.stock_snapshots (observed_at DESC, station_id);

-- 2.0 migration: an INFO-200 response is a complete confirmed empty source
-- slot. It is distinct from a failed/missing collection and may be used when
-- constructing zero-demand training rows.
ALTER TABLE public.collection_slots
    DROP CONSTRAINT IF EXISTS collection_slots_status_check;
ALTER TABLE public.collection_slots
    ADD CONSTRAINT collection_slots_status_check
    CHECK (status IN ('success', 'empty'));
ALTER TABLE public.collection_slots
    DROP CONSTRAINT IF EXISTS collection_slots_raw_rows_check;
ALTER TABLE public.collection_slots
    ADD CONSTRAINT collection_slots_raw_rows_check CHECK (raw_rows >= 0);
"""


class LiveOperationsError(RuntimeError):
    """A live collection or persistence operation cannot be completed."""


@dataclass(frozen=True)
class CollectionResult:
    source_date: date
    source_hour: int
    attempted_at: datetime
    collected_at: datetime
    raw_rows: int
    event_rows: tuple[tuple[date, int, date, int, str, str, int], ...]
    status: str = "success"


def load_neon_database_url() -> str:
    """Return the Neon connection URL without exposing it in errors or logs."""
    value = load_secret("NEON_DATABASE_URL") or load_secret("DATABASE_URL", "Neon_key")
    if not value:
        raise LiveOperationsError("NEON_DATABASE_URL 환경 변수 또는 .streamlit/secrets.toml의 Neon_key가 필요합니다.")
    return value


def database_target_id(branch: str | None, database: str) -> str | None:
    """Identify a Neon branch/database without printing its role, endpoint or credentials."""
    return sha256(f"{branch}\0{database}".encode()).hexdigest()[:12] if branch else None


def check_operations_database(database_url: str) -> dict:
    from psycopg.conninfo import make_conninfo

    with closing(_connect(make_conninfo(database_url, connect_timeout=8))) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("""SELECT current_setting('neon.branch_id', true), current_database(),
                       to_regclass('gorufleet_collection.runs') IS NOT NULL""")
        branch, database, has_journal = cur.fetchone()
    return {"database_target": database_target_id(branch, database), "collection_journal": has_journal}


def load_seoul_api_key() -> str:
    value = load_secret("SEOUL_OPENAPI_KEY")
    if not value:
        raise LiveOperationsError("SEOUL_OPENAPI_KEY 환경 변수가 필요합니다.")
    return value


def _parse_api_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    # Seoul API timestamps are KST and normally naïve.  Keep their calendar
    # date/hour; no UTC conversion is appropriate for hourly demand aggregates.
    return parsed.replace(tzinfo=None)


def count_hourly_events(rows: Iterable[dict], gangseo_ids: set[str]) -> Counter:
    """Aggregate valid Gangseo rent/return events by their *actual* event time."""
    counts: Counter = Counter()
    for row in rows:
        try:
            minutes = float(row["USE_MIN"])
            distance = float(row["USE_DST"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (isfinite(minutes) and isfinite(distance) and minutes >= 1 and distance >= 100):
            continue
        for korean_type, time_field, station_field in (
            ("대여", "RENT_DT", "RENT_STATION_ID"),
            ("반납", "RTN_DT", "RETURN_STATION_ID"),
        ):
            station_id = str(row.get(station_field) or "").strip()
            event_time = _parse_api_time(row.get(time_field))
            if station_id in gangseo_ids and event_time is not None:
                counts[(event_time.date(), event_time.hour, station_id, korean_type)] += 1
    return counts


def collect_rent_hour(
    source_date: date,
    source_hour: int,
    api_key: str,
    gangseo_ids: set[str],
    *,
    getter: Callable[[str], dict] = request_json,
    row_filter: Callable[[dict], bool] | None = None,
) -> CollectionResult:
    """Fetch one source slot and build replacement-ready aggregate rows.

    ``fetch_all`` rejects changing page totals and malformed pages. An
    ``INFO-200`` empty response is stored as a confirmed ``empty`` source slot
    only when no earlier successful aggregate exists for that source slot.
    """
    if not 0 <= int(source_hour) <= 23:
        raise ValueError("source_hour는 0~23 사이여야 합니다.")
    attempted_at = datetime.now(UTC)
    batch = fetch_all(
        api_key, "tbCycleRentData", "rentData", (source_date.isoformat(), str(int(source_hour))),
        getter=getter,
    )
    collected_at = datetime.now(UTC)
    if batch.no_rows or batch.reported_count == 0:
        return CollectionResult(
            source_date, int(source_hour), attempted_at, collected_at, 0, (), "empty"
        )
    rows = batch.rows if row_filter is None else filter(row_filter, batch.rows)
    counts = count_hourly_events(rows, gangseo_ids)
    event_rows = tuple(
        (source_date, int(source_hour), event_date, event_hour, station_id, EVENT_TYPES[event_type], int(count))
        for (event_date, event_hour, station_id, event_type), count in sorted(counts.items())
    )
    return CollectionResult(
        source_date, int(source_hour), attempted_at, collected_at, batch.reported_count, event_rows
    )


def _connect(database_url: str):
    try:
        import psycopg
    except ImportError as exc:
        raise LiveOperationsError("Neon 연결에는 psycopg 패키지가 필요합니다.") from exc
    try:
        return psycopg.connect(database_url)
    except Exception as exc:
        raise LiveOperationsError("Neon 데이터베이스에 연결하지 못했습니다.") from exc


def initialize_database(database_url: str) -> None:
    with closing(_connect(database_url)) as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
        conn.commit()


def save_collection(result: CollectionResult, database_url: str) -> None:
    """Atomically replace a successful source slot and only that source slot."""
    if result.status not in {"success", "empty"}:
        raise LiveOperationsError("저장할 수집 상태가 올바르지 않습니다.")
    if result.status == "success" and result.raw_rows <= 0:
        raise LiveOperationsError("성공 수집에는 원본 행이 필요합니다.")
    if result.status == "empty" and (result.raw_rows != 0 or result.event_rows):
        raise LiveOperationsError("빈 수집 슬롯의 원본 또는 집계 행이 올바르지 않습니다.")
    with closing(_connect(database_url)) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.collection_slots (
                        source_date, source_hour, status, attempted_at,
                        last_success_at, raw_rows, counted_with_missing_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, NULL)
                    ON CONFLICT (source_date, source_hour) DO UPDATE SET
                        status = EXCLUDED.status,
                        attempted_at = EXCLUDED.attempted_at,
                        last_success_at = EXCLUDED.last_success_at,
                        raw_rows = EXCLUDED.raw_rows,
                        counted_with_missing_id = EXCLUDED.counted_with_missing_id
                    WHERE EXCLUDED.status = 'success'
                       OR public.collection_slots.status <> 'success'
                    RETURNING source_date
                    """,
                    (result.source_date, result.source_hour, result.status,
                     result.attempted_at, result.collected_at, result.raw_rows),
                )
                written = cur.fetchone() is not None
                # A later empty response is not allowed to erase a prior
                # non-empty success, including its slot_events.
                if not written:
                    return
                cur.execute(
                    "DELETE FROM public.slot_events WHERE source_date = %s AND source_hour = %s",
                    (result.source_date, result.source_hour),
                )
                if result.event_rows:
                    cur.executemany(
                        """
                        INSERT INTO public.slot_events (
                            source_date, source_hour, event_date, event_hour,
                            station_id, event_type, event_count
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        result.event_rows,
                    )


def collect_and_save_hour(
    source_date: date, source_hour: int, api_key: str, database_url: str, gangseo_ids: set[str]
) -> CollectionResult:
    result = collect_rent_hour(source_date, source_hour, api_key, gangseo_ids)
    save_collection(result, database_url)
    return result


def collect_and_save_day(
    source_date: date, api_key: str, database_url: str, gangseo_ids: set[str]
) -> tuple[list[CollectionResult], list[tuple[int, str]]]:
    """Collect every source hour without letting one failure skip later slots.

    Failed slots are returned to the caller and leave any earlier success in
    the database intact.  Their errors are deliberately generic and contain
    neither request URL nor credentials.
    """
    results = []
    failures = []
    for source_hour in range(24):
        try:
            results.append(collect_and_save_hour(source_date, source_hour, api_key, database_url, gangseo_ids))
        except (FeedError, LiveOperationsError) as exc:
            failures.append((source_hour, str(exc)))
    return results, failures


def get_complete_slot_keys(
    database_url: str,
    start_date: date,
    end_date: date,
) -> set[tuple[date, int]]:
    """Return source slots already confirmed as either non-empty or empty."""
    with closing(_connect(database_url)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT source_date, source_hour
                FROM public.collection_slots
                WHERE source_date BETWEEN %s AND %s
                  AND status IN ('success', 'empty')
                """,
                (start_date, end_date),
            )
            return {(row[0], int(row[1])) for row in cur.fetchall()}


class _BackfillRequests:
    """Share an upstream cooldown across workers and stop between requests."""

    def __init__(self):
        self.stopped = Event()
        self._lock = Lock()
        self._resume_at = 0.0

    def check_running(self) -> None:
        if self.stopped.is_set():
            raise CancelledError()

    def defer(self, seconds: float) -> None:
        with self._lock:
            self._resume_at = max(self._resume_at, monotonic() + seconds)

    def get(self, url: str) -> dict:
        while True:
            self.check_running()
            with self._lock:
                delay = self._resume_at - monotonic()
            if delay <= 0:
                return request_json(url)
            self.stopped.wait(min(delay, 60))


def collect_backfill_hour(
    source_date: date,
    source_hour: int,
    api_key: str,
    gangseo_ids: set[str],
    requests: _BackfillRequests,
    *,
    row_filter: Callable[[dict], bool] | None = None,
) -> CollectionResult:
    """Fetch and aggregate a backfill slot with retries, without persisting it."""
    for attempt in range(BACKFILL_RETRIES + 1):
        requests.check_running()
        try:
            result = collect_rent_hour(
                source_date, source_hour, api_key, gangseo_ids, getter=requests.get, row_filter=row_filter,
            )
        except FeedError as exc:
            if not exc.retryable:
                raise
            delay = 2 ** attempt + uniform(0, 0.5)
            if exc.rate_limited or exc.retry_after is not None:
                # Don't launch more pages from any worker while the API is throttling.
                requests.defer(max(delay, exc.retry_after or 0))
            if attempt == BACKFILL_RETRIES:
                raise
            if requests.stopped.wait(delay):
                raise CancelledError() from None
            continue

        requests.check_running()
        return result


def _collect_backfill_slot(
    source_date: date,
    source_hour: int,
    api_key: str,
    database_url: str,
    gangseo_ids: set[str],
    requests: _BackfillRequests,
) -> None:
    result = collect_backfill_hour(source_date, source_hour, api_key, gangseo_ids, requests)
    save_collection(result, database_url)


def collect_and_save_range(
    start_date: date,
    end_date: date,
    api_key: str,
    database_url: str,
    gangseo_ids: set[str],
    *,
    refresh_complete: bool = False,
    max_workers: int = DEFAULT_BACKFILL_WORKERS,
) -> dict[str, object]:
    """Backfill an inclusive date range with independent source-slot workers.

    Completed source slots are skipped by default, so rerunning this operation
    requests only missing or failed hours and never duplicates aggregates.
    Set ``refresh_complete`` only when intentionally re-querying existing
    complete slots for delayed upstream corrections.
    """
    _validate_backfill_range(start_date, end_date, max_workers)
    completed = set() if refresh_complete else get_complete_slot_keys(
        database_url, start_date, end_date
    )

    def collect(source_date, source_hour, requests):
        _collect_backfill_slot(source_date, source_hour, api_key, database_url, gangseo_ids, requests)

    return run_slot_backfill(start_date, end_date, completed, collect, max_workers=max_workers)


def _validate_backfill_range(start_date: date, end_date: date, max_workers: int) -> None:
    if end_date < start_date:
        raise ValueError("end_date는 start_date보다 빠를 수 없습니다.")
    if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
        raise ValueError("max_workers는 1 이상의 정수여야 합니다.")


def run_slot_backfill(
    start_date: date,
    end_date: date,
    completed: set[tuple[date, int]],
    collect: Callable[[date, int, _BackfillRequests], None],
    *,
    max_workers: int = DEFAULT_BACKFILL_WORKERS,
) -> dict[str, object]:
    """Schedule independent source hours; the caller controls persistence."""
    _validate_backfill_range(start_date, end_date, max_workers)
    total = ((end_date - start_date).days + 1) * 24
    work = [
        (source_date, hour)
        for source_date in (
            start_date + timedelta(days=offset) for offset in range(total // 24)
        )
        for hour in range(24)
        if (source_date, hour) not in completed
    ]
    skipped = total - len(work)
    saved = 0
    failures: list[tuple[date, int, str]] = []
    started = monotonic()

    def show_progress(now: float) -> None:
        processed = saved + len(failures)
        rate = processed / max(now - started, 0.001)
        remaining = len(work) - processed
        eta = "계산 중" if remaining else "0:00:00"
        if rate:
            eta = str(timedelta(seconds=round(remaining / rate)))
        print(
            f"백필 {(skipped + processed) / total:.1%} ({skipped + processed:,}/{total:,}) | "
            f"저장 {saved:,} · 기존 완료 {skipped:,} · 실패 {len(failures):,} | "
            f"{rate * 60:.1f}슬롯/분 · 예상 잔여 {eta}",
            flush=True,
        )

    show_progress(started)
    if work:
        remaining_slots = iter(work)
        requests = _BackfillRequests()
        executor = ThreadPoolExecutor(max_workers=max_workers)
        pending = {}
        last_update = started

        def submit_next() -> None:
            slot = next(remaining_slots, None)
            if slot is not None:
                future = executor.submit(collect, *slot, requests)
                pending[future] = slot

        try:
            for _ in range(min(max_workers, len(work))):
                submit_next()
            while pending:
                done, _ = wait(pending, timeout=5, return_when=FIRST_COMPLETED)
                for future in done:
                    slot = pending.pop(future)
                    try:
                        future.result()
                    except (FeedError, LiveOperationsError) as exc:
                        failures.append((*slot, str(exc)))
                    except Exception as exc:
                        # Database and unexpected worker errors may contain credentials.
                        failures.append((*slot, f"수집 또는 저장 실패 ({type(exc).__name__})"))
                    else:
                        saved += 1
                    submit_next()
                now = monotonic()
                if not pending or now - last_update >= 5:
                    show_progress(now)
                    last_update = now
        except KeyboardInterrupt:
            requests.stopped.set()
            print("백필 중단 요청을 받았습니다. 같은 날짜 범위로 실행하면 저장된 시간대부터 이어집니다.", flush=True)
            raise
        finally:
            requests.stopped.set()
            executor.shutdown(wait=True, cancel_futures=True)

    failures.sort()
    return {
        "start_date": start_date,
        "end_date": end_date,
        "saved_slots": saved,
        "skipped_complete_slots": skipped,
        "failed_slots": failures,
    }


def collect_stock(
    api_key: str, gangseo_ids: set[str], *, max_pages: int = BIKE_LIST_MAX_PAGES,
) -> tuple[datetime, list[tuple[datetime, str, int]]]:
    """Fetch all bikeList pages and return only matched Gangseo station stock."""
    snapshot = fetch_bike_stock_snapshot(api_key, gangseo_ids, max_pages=max_pages)
    if not snapshot.stocks:
        raise LiveOperationsError("현재 재고 API에서 강서구 정류소를 확인하지 못했습니다.")
    return snapshot.observed_at, snapshot.matched_rows()


def save_stock_snapshot(observed_at: datetime, rows: list[tuple[datetime, str, int]], database_url: str) -> None:
    if not rows:
        raise LiveOperationsError("저장할 현재 재고가 없습니다.")
    with closing(_connect(database_url)) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO public.stock_snapshots (observed_at, station_id, bike_count)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (observed_at, station_id) DO UPDATE SET bike_count = EXCLUDED.bike_count
                    """, rows
                )


def collect_and_save_stock(api_key: str, database_url: str, gangseo_ids: set[str]) -> tuple[datetime, int]:
    observed_at, rows = collect_stock(api_key, gangseo_ids)
    save_stock_snapshot(observed_at, rows, database_url)
    return observed_at, len(rows)


def read_live_data(database_url: str, start_date: date, end_date: date) -> dict[str, object]:
    """Read live usage and the latest complete stock snapshot for Streamlit.

    The result intentionally has no implicit zero-filled stock rows.  A station
    absent from ``stock`` is unconfirmed, while a present row with ``0`` is a
    confirmed zero-bike observation.
    """
    if end_date < start_date:
        raise ValueError("end_date는 start_date보다 빠를 수 없습니다.")
    try:
        import pandas as pd
    except ImportError as exc:
        raise LiveOperationsError("Streamlit 조회에는 pandas 패키지가 필요합니다.") from exc
    with closing(_connect(database_url)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT event_date, event_hour, station_id,
                    SUM(event_count) FILTER (WHERE event_type = 'rent') AS rent_actual,
                    SUM(event_count) FILTER (WHERE event_type = 'return') AS return_actual
                FROM public.slot_events
                WHERE event_date BETWEEN %s AND %s
                GROUP BY event_date, event_hour, station_id
                ORDER BY event_date, event_hour, station_id
                """, (start_date, end_date),
            )
            events = pd.DataFrame(
                cur.fetchall(), columns=["event_date", "event_hour", "station_id", "rent_actual", "return_actual"]
            )
            cur.execute("SELECT MAX(observed_at) FROM public.stock_snapshots")
            stock_observed_at = cur.fetchone()[0]
            if stock_observed_at is None:
                stock = pd.DataFrame(columns=["station_id", "bike_count"])
            else:
                cur.execute(
                    "SELECT station_id, bike_count FROM public.stock_snapshots WHERE observed_at = %s",
                    (stock_observed_at,),
                )
                stock = pd.DataFrame(cur.fetchall(), columns=["station_id", "bike_count"])
            cur.execute(
                """
                SELECT MAX(last_success_at), MAX(event_date)
                FROM public.collection_slots AS slots
                LEFT JOIN public.slot_events AS events
                  ON events.source_date = slots.source_date AND events.source_hour = slots.source_hour
                """
            )
            last_collection_at, latest_event_date = cur.fetchone()
    return {
        "events": events,
        "stock": stock,
        "stock_observed_at": stock_observed_at,
        "last_collection_at": last_collection_at,
        "latest_event_date": latest_event_date,
    }


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("날짜는 YYYY-MM-DD 형식이어야 합니다.") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("init-db")
    subparsers.add_parser("check-db")
    hour_parser = subparsers.add_parser("collect-hour")
    hour_parser.add_argument("--date", type=_parse_date, required=True)
    hour_parser.add_argument("--hour", type=int, choices=range(24), required=True)
    day_parser = subparsers.add_parser("collect-day")
    day_parser.add_argument("--date", type=_parse_date, required=True)
    backfill_parser = subparsers.add_parser("backfill")
    backfill_parser.add_argument("--end-date", type=_parse_date, required=True)
    backfill_parser.add_argument("--days", type=int, default=90, choices=range(1, 91))
    backfill_parser.add_argument(
        "--refresh-complete", action="store_true",
        help="완결된 슬롯도 지연 반영 확인을 위해 다시 수집합니다.",
    )
    training_backfill_parser = subparsers.add_parser("backfill-training-window")
    training_backfill_parser.add_argument("--end-date", type=_parse_date, required=True)
    training_backfill_parser.add_argument("--days", type=int, default=90, choices=range(1, 91))
    training_backfill_parser.add_argument(
        "--return-lookback-days", type=int, default=1,
        help="학습 시작 전 대여의 늦은 반납을 포착할 추가 원본 일수입니다.",
    )
    training_backfill_parser.add_argument("--refresh-complete", action="store_true")
    for backfill_command in (backfill_parser, training_backfill_parser):
        backfill_command.add_argument(
            "--max-workers", type=int, default=DEFAULT_BACKFILL_WORKERS,
            help="동시에 처리할 수집 시간대 수 (기본값: 3개)",
        )
    subparsers.add_parser("collect-stock")
    args = parser.parse_args()

    database_url = load_neon_database_url()
    if args.command == "check-db":
        info = check_operations_database(database_url)
        print(f"Neon 운영 대상 코드: {info['database_target'] or '미확인'}")
        print(f"Vercel 수집 기록: {'있음' if info['collection_journal'] else '없음'}")
        return
    if args.command == "init-db":
        initialize_database(database_url)
        print("Neon 테이블 초기화 완료")
        return
    api_key = load_seoul_api_key()
    gangseo_ids = load_gangseo_ids()
    if args.command == "collect-hour":
        result = collect_and_save_hour(args.date, args.hour, api_key, database_url, gangseo_ids)
        print(f"저장 완료 | {result.source_date} {result.source_hour:02d}시 | 원본 {result.raw_rows:,}행 | 집계 {sum(row[-1] for row in result.event_rows):,}건")
    elif args.command == "collect-day":
        results, failures = collect_and_save_day(args.date, api_key, database_url, gangseo_ids)
        print(f"저장 완료 | {args.date.isoformat()} | {len(results)}/24 시간대")
        for source_hour, message in failures:
            print(f"미저장 | {source_hour:02d}시 | {message}")
    elif args.command in {"backfill", "backfill-training-window"}:
        training_window = args.command == "backfill-training-window"
        lookback_days = max(0, getattr(args, "return_lookback_days", 0))
        target_start = args.end_date - timedelta(days=args.days - 1)
        start_date = target_start - timedelta(days=lookback_days)
        report = collect_and_save_range(
            start_date, args.end_date, api_key, database_url, gangseo_ids,
            refresh_complete=args.refresh_complete, max_workers=args.max_workers,
        )
        description = "학습 원본 백필" if training_window else "백필"
        print(
            f"{description} 완료 | {start_date.isoformat()}~{args.end_date.isoformat()} | "
            f"저장 {report['saved_slots']:,} | 기존 완결 건너뜀 {report['skipped_complete_slots']:,} | "
            f"실패 {len(report['failed_slots']):,}"
        )
        for failed_date, source_hour, message in report["failed_slots"]:
            print(f"미저장 | {failed_date.isoformat()} {source_hour:02d}시 | {message}")
    else:
        observed_at, matched_count = collect_and_save_stock(api_key, database_url, gangseo_ids)
        print(f"현재 재고 저장 완료 | {observed_at.isoformat()} | 강서구 {matched_count:,}개 정류소")


if __name__ == "__main__":
    main()
