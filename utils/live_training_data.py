"""Build validated hourly model-training data from GoruFleet live aggregates.

Usage::

    python -m utils.live_training_data build --end-date 2026-12-17 --days 90 \
        --return-lookback-days 1

The resulting CSV has exactly these model columns: 기준_날짜, 기준_시간대,
정류소_ID, 대여, 반납.  It only creates zeroes for dates whose source slots
are complete and stations whose operation could be confirmed.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from utils.live_operations import LiveOperationsError, _connect, load_neon_database_url
from utils.live_data_probe import load_gangseo_ids


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = ROOT / "outputs" / "live_training"
MODEL_COLUMNS = ["기준_날짜", "기준_시간대", "정류소_ID", "대여", "반납"]


@dataclass(frozen=True)
class TrainingBuildReport:
    requested_start: date
    requested_end: date
    included_dates: tuple[date, ...]
    incomplete_dates: tuple[date, ...]
    unverified_station_ids: tuple[str, ...]
    row_count: int
    rent_total: int
    return_total: int
    return_lookback_days: int = 1


def _normalise_date_column(frame: pd.DataFrame, column: str) -> pd.Series:
    return pd.to_datetime(frame[column], errors="raise").dt.date


def _complete_source_dates(slot_status: pd.DataFrame) -> set[date]:
    """A source date is complete only when every one of its 24 hours is final."""
    if slot_status.empty:
        return set()
    data = slot_status.copy()
    data["source_date"] = _normalise_date_column(data, "source_date")
    data["source_hour"] = pd.to_numeric(data["source_hour"], errors="coerce")
    data = data[
        data["status"].isin(["success", "empty"])
        & data["source_hour"].between(0, 23)
    ]
    grouped = data.groupby("source_date")["source_hour"].agg(lambda values: set(values.astype(int)))
    return {day for day, hours in grouped.items() if hours == set(range(24))}


def eligible_training_dates(
    slot_status: pd.DataFrame,
    start_date: date,
    end_date: date,
    return_lookback_days: int,
) -> tuple[list[date], list[date]]:
    """Require target source day plus prior source coverage for late returns."""
    if return_lookback_days < 0:
        raise ValueError("return_lookback_days는 0 이상이어야 합니다.")
    complete_dates = _complete_source_dates(slot_status)
    included, incomplete = [], []
    current = start_date
    while current <= end_date:
        needed = {current - timedelta(days=offset) for offset in range(return_lookback_days + 1)}
        (included if needed.issubset(complete_dates) else incomplete).append(current)
        current += timedelta(days=1)
    return included, incomplete


def compare_training_stations(
    events: pd.DataFrame,
    legacy_station_ids: set[str],
    gangseo_station_ids: set[str],
) -> pd.DataFrame:
    """Compare the 1.0 roster with positive rent/return counts in the queried event window."""
    counts = pd.to_numeric(events["event_count"], errors="raise")
    station = events["station_id"].astype("string").str.strip()
    observed = counts.gt(0) & events["event_type"].isin(["rent", "return"])
    totals = (
        events.loc[observed, ["event_type"]]
        .assign(station_id=station[observed], event_count=counts[observed])
        .dropna(subset=["station_id"])
        .groupby(["station_id", "event_type"])["event_count"]
        .sum()
        .unstack(fill_value=0)
    )
    ids = sorted(legacy_station_ids | gangseo_station_ids | (set(totals.index) - {""}))
    audit = pd.DataFrame({"정류소_ID": ids})
    audit["1.0 포함"] = audit["정류소_ID"].isin(legacy_station_ids)
    audit["강서구 마스터"] = audit["정류소_ID"].isin(gangseo_station_ids)
    totals = totals.reindex(index=ids, columns=["rent", "return"]).fillna(0)
    audit[["대여", "반납"]] = totals.to_numpy(dtype="int64")
    audit["2.0 이용 확인"] = audit[["대여", "반납"]].sum(axis=1).gt(0)
    audit["2.0 학습 후보"] = audit["강서구 마스터"] & audit["2.0 이용 확인"]
    return audit


def build_training_frame(
    events: pd.DataFrame,
    slot_status: pd.DataFrame,
    station_ids: set[str],
    start_date: date,
    end_date: date,
    *,
    return_lookback_days: int = 1,
    operating_station_ids: set[str] | None = None,
    allow_partial: bool = False,
) -> tuple[pd.DataFrame, TrainingBuildReport]:
    """Create a full station×date×hour grid with validated zero-demand rows.

    Events are keyed by ``event_date``/``event_hour``; therefore returns from
    a ride rented before ``start_date`` are included when their source slot is
    present in the supplied lookback coverage.  A missing source slot never
    silently becomes a zero-filled target day.
    """
    if end_date < start_date:
        raise ValueError("end_date는 start_date보다 빠를 수 없습니다.")
    normalised_stations = {str(station).strip() for station in station_ids if str(station).strip()}
    if not normalised_stations:
        raise LiveOperationsError("학습 대상 강서구 정류소가 없습니다.")
    included_dates, incomplete_dates = eligible_training_dates(
        slot_status, start_date, end_date, return_lookback_days
    )
    if incomplete_dates and not allow_partial:
        preview = ", ".join(day.isoformat() for day in incomplete_dates[:5])
        raise LiveOperationsError(
            f"완결되지 않은 학습일이 {len(incomplete_dates)}일 있습니다 ({preview}). "
            "백필을 재실행하거나 --allow-partial을 사용하세요."
        )
    if not included_dates:
        raise LiveOperationsError("완전한 원본 슬롯이 있는 학습일이 없습니다.")

    operating = normalised_stations if operating_station_ids is None else {
        str(station).strip() for station in operating_station_ids if str(station).strip()
    }
    unverified = sorted(normalised_stations - operating)
    if unverified and not allow_partial:
        raise LiveOperationsError(
            f"운영 여부를 확인하지 못한 정류소가 {len(unverified)}개 있습니다: {', '.join(unverified[:10])}"
        )
    final_stations = sorted(normalised_stations.intersection(operating))
    if not final_stations:
        raise LiveOperationsError("운영이 확인된 학습 대상 정류소가 없습니다.")

    grid = pd.MultiIndex.from_product(
        [included_dates, range(24), final_stations],
        names=["기준_날짜", "기준_시간대", "정류소_ID"],
    ).to_frame(index=False)
    if events.empty:
        aggregated = pd.DataFrame(columns=["기준_날짜", "기준_시간대", "정류소_ID", "대여", "반납"])
    else:
        required = {"event_date", "event_hour", "station_id", "event_type", "event_count"}
        missing = required - set(events.columns)
        if missing:
            raise ValueError(f"이벤트 데이터 필수 컬럼이 없습니다: {sorted(missing)}")
        data = events.copy()
        data["기준_날짜"] = _normalise_date_column(data, "event_date")
        data["기준_시간대"] = pd.to_numeric(data["event_hour"], errors="raise").astype(int)
        data["정류소_ID"] = data["station_id"].astype(str).str.strip()
        data["event_count"] = pd.to_numeric(data["event_count"], errors="raise").astype(int)
        data = data[
            data["기준_날짜"].isin(included_dates)
            & data["정류소_ID"].isin(final_stations)
            & data["기준_시간대"].between(0, 23)
        ]
        aggregated = (
            data.pivot_table(
                index=["기준_날짜", "기준_시간대", "정류소_ID"],
                columns="event_type", values="event_count", aggfunc="sum", fill_value=0,
            )
            .rename(columns={"rent": "대여", "return": "반납"})
            .reset_index()
        )
        for column in ("대여", "반납"):
            if column not in aggregated:
                aggregated[column] = 0
        aggregated = aggregated[["기준_날짜", "기준_시간대", "정류소_ID", "대여", "반납"]]

    output = grid.merge(
        aggregated, on=["기준_날짜", "기준_시간대", "정류소_ID"], how="left", validate="one_to_one"
    )
    output[["대여", "반납"]] = output[["대여", "반납"]].fillna(0).astype(int)
    output["기준_날짜"] = pd.to_datetime(output["기준_날짜"]).dt.normalize()
    output = output[MODEL_COLUMNS].sort_values(MODEL_COLUMNS[:3]).reset_index(drop=True)
    expected_rows = len(included_dates) * 24 * len(final_stations)
    if len(output) != expected_rows or output.isna().any().any():
        raise LiveOperationsError("학습 패널 행 수 또는 결측값 검증에 실패했습니다.")
    report = TrainingBuildReport(
        requested_start=start_date,
        requested_end=end_date,
        included_dates=tuple(included_dates),
        incomplete_dates=tuple(incomplete_dates),
        unverified_station_ids=tuple(unverified),
        row_count=len(output),
        rent_total=int(output["대여"].sum()),
        return_total=int(output["반납"].sum()),
        return_lookback_days=return_lookback_days,
    )
    return output, report


def read_training_inputs(
    database_url: str,
    start_date: date,
    end_date: date,
    return_lookback_days: int,
    *,
    include_stock_evidence: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame, set[str]]:
    """Read required source slots/events plus operation evidence from Neon."""
    source_start = start_date - timedelta(days=return_lookback_days)
    with closing(_connect(database_url)) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute(
                """
                SELECT source_date, source_hour, status
                FROM public.collection_slots
                WHERE source_date BETWEEN %s AND %s
                """, (source_start, end_date),
            )
            slots = pd.DataFrame(cur.fetchall(), columns=["source_date", "source_hour", "status"])
            cur.execute(
                """
                SELECT source_date, source_hour, event_date, event_hour, station_id, event_type, event_count
                FROM public.slot_events
                WHERE source_date BETWEEN %s AND %s
                  AND event_date BETWEEN %s AND %s
                """, (source_start, end_date, start_date, end_date),
            )
            events = pd.DataFrame(cur.fetchall(), columns=[
                "source_date", "source_hour", "event_date", "event_hour", "station_id", "event_type", "event_count",
            ])
            snapshot_ids = set()
            if include_stock_evidence:
                cur.execute("SELECT DISTINCT station_id FROM public.stock_snapshots")
                snapshot_ids = {str(row[0]).strip() for row in cur.fetchall()}
    event_ids = set(events["station_id"].astype(str).str.strip()) if not events.empty else set()
    return slots, events, event_ids | snapshot_ids


def build_from_neon(
    database_url: str,
    start_date: date,
    end_date: date,
    *,
    return_lookback_days: int = 1,
    allow_partial: bool = False,
) -> tuple[pd.DataFrame, TrainingBuildReport]:
    slots, events, operating_ids = read_training_inputs(
        database_url, start_date, end_date, return_lookback_days
    )
    return build_training_frame(
        events, slots, load_gangseo_ids(), start_date, end_date,
        return_lookback_days=return_lookback_days,
        operating_station_ids=operating_ids,
        allow_partial=allow_partial,
    )


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("날짜는 YYYY-MM-DD 형식이어야 합니다.") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", nargs="?", default="build")
    parser.add_argument("--end-date", type=_parse_date, required=True)
    parser.add_argument("--days", type=int, default=90, choices=range(1, 91))
    parser.add_argument("--return-lookback-days", type=int, default=1)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    start_date = args.end_date - timedelta(days=args.days - 1)
    data, report = build_from_neon(
        load_neon_database_url(), start_date, args.end_date,
        return_lookback_days=args.return_lookback_days,
        allow_partial=args.allow_partial,
    )
    output_path = args.output or DEFAULT_OUTPUT_DIR / (
        f"live_training_{start_date:%Y%m%d}_{args.end_date:%Y%m%d}.csv"
    )
    if not output_path.is_absolute():
        output_path = ROOT / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    data.to_csv(output_path, index=False, encoding="utf-8-sig")
    print(f"학습 데이터 저장 | {output_path}")
    print(
        f"대상 정류소 {data['정류소_ID'].nunique():,}개 | 일수 {len(report.included_dates):,}일 | "
        f"행 {report.row_count:,} | 대여 {report.rent_total:,} | 반납 {report.return_total:,} | "
        f"결측 {int(data.isna().sum().sum())}"
    )
    if report.incomplete_dates:
        print(f"제외된 불완전 일자 {len(report.incomplete_dates)}일")
    if report.unverified_station_ids:
        print(f"제외된 운영 미확인 정류소 {len(report.unverified_station_ids)}개")


if __name__ == "__main__":
    main()
