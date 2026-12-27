"""Collect the Gangseo-to-Gangseo demand experiment into local files."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd

from utils.live_data_probe import ROOT, load_gangseo_ids
from utils.live_operations import (
    DEFAULT_BACKFILL_WORKERS,
    _validate_backfill_range,
    collect_backfill_hour,
    run_slot_backfill,
)
from utils.live_training_data import build_training_frame


DEFAULT_STATIONS = ROOT / "outputs" / "station_ids_v2.csv"


def collect_internal_training_csv(
    api_key: str,
    start_date: date = date(2026, 11, 4),
    end_date: date = date(2026, 12, 17),
    *,
    station_ids_path: str | Path = DEFAULT_STATIONS,
    output_path: str | Path | None = None,
    max_workers: int = DEFAULT_BACKFILL_WORKERS,
) -> dict[str, object]:
    """Collect internal trips and publish a complete panel for the verified cohort.

    Only the Seoul API and local files are used. Rerun with the same arguments to
    resume from the local source-slot checkpoint. A failed slot blocks CSV export.
    """
    _validate_backfill_range(start_date, end_date, max_workers)
    if not api_key.strip():
        raise ValueError("서울시 API 키가 필요합니다.")
    source_start = start_date - timedelta(days=1)
    stations = pd.read_csv(station_ids_path, dtype="string")["station_id"].str.strip()
    station_ids = set(stations.dropna()) - {""}
    gangseo_ids = load_gangseo_ids()
    if len(stations) != 188 or len(station_ids) != 188 or not station_ids <= gangseo_ids:
        raise ValueError("비교를 마친 강서구 정류소 ID 188개가 필요합니다.")

    output = Path(output_path) if output_path is not None else (
        ROOT / "outputs" / "experiments" / f"gangseo_internal_{start_date:%Y%m%d}_{end_date:%Y%m%d}.csv"
    )
    if output.exists():
        raise FileExistsError(f"이미 생성된 실험 CSV가 있습니다. {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = output.with_suffix(".slots.sqlite3")
    configuration = json.dumps({
        "version": 1,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "station_ids": sorted(station_ids),
        "gangseo_ids": sorted(gangseo_ids),
    })
    with closing(sqlite3.connect(checkpoint)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1), config TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS slots (
                source_date TEXT NOT NULL, source_hour INTEGER NOT NULL,
                status TEXT NOT NULL, raw_rows INTEGER NOT NULL, events TEXT NOT NULL,
                PRIMARY KEY (source_date, source_hour)
            )
        """)
        conn.execute("INSERT OR IGNORE INTO settings VALUES (1, ?)", (configuration,))
        if conn.execute("SELECT config FROM settings WHERE id = 1").fetchone()[0] != configuration:
            raise ValueError("기존 실험 체크포인트와 기간 또는 정류소 목록이 다릅니다. 다른 CSV 경로를 지정하세요.")
        completed = {
            (date.fromisoformat(day), hour)
            for day, hour in conn.execute("SELECT source_date, source_hour FROM slots")
        }

    def is_internal(row: dict) -> bool:
        departure = str(row.get("RENT_STATION_ID") or "").strip()
        arrival = str(row.get("RETURN_STATION_ID") or "").strip()
        return departure in gangseo_ids and arrival in gangseo_ids

    def collect(source_date, source_hour, requests):
        result = collect_backfill_hour(
            source_date, source_hour, api_key, station_ids, requests, row_filter=is_internal,
        )
        aggregate = [
            (event_date.isoformat(), event_hour, station_id, event_type, count)
            for _, _, event_date, event_hour, station_id, event_type, count in result.event_rows
        ]
        requests.check_running()
        with closing(sqlite3.connect(checkpoint, timeout=30)) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO slots VALUES (?, ?, ?, ?, ?)",
                (source_date.isoformat(), source_hour, result.status, result.raw_rows, json.dumps(aggregate)),
            )

    backfill = run_slot_backfill(
        source_start, end_date, completed, collect, max_workers=max_workers,
    )
    summary = {**backfill, "checkpoint_path": checkpoint, "output_path": None, "training": None}
    if backfill["failed_slots"]:
        return summary

    with closing(sqlite3.connect(checkpoint)) as conn:
        rows = conn.execute("SELECT source_date, source_hour, status, events FROM slots").fetchall()
    slots = pd.DataFrame([(day, hour, status) for day, hour, status, _ in rows],
                         columns=["source_date", "source_hour", "status"])
    events = pd.DataFrame.from_records(
        (event for _, _, _, payload in rows for event in json.loads(payload)),
        columns=["event_date", "event_hour", "station_id", "event_type", "event_count"],
    )
    panel, report = build_training_frame(
        events, slots, station_ids, start_date, end_date,
        return_lookback_days=1, operating_station_ids=station_ids,
    )

    # Publish only a complete CSV and preserve any existing output.
    with NamedTemporaryFile(dir=output.parent, suffix=".tmp", delete=False) as stream:
        temp_path = Path(stream.name)
    try:
        panel.to_csv(temp_path, index=False, encoding="utf-8-sig")
        os.link(temp_path, output)
    finally:
        temp_path.unlink()
    return {**summary, "output_path": output, "training": report}
