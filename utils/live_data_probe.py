"""Validate Seoul live feeds before connecting them to operational decisions.

Read-only: no rides, demographics, keys, or individual identifiers are written.
Run from project root: python -m utils.live_data_probe --hours 4
"""
from __future__ import annotations

import argparse
import csv
import getpass
import json
import logging
import math
import os
import re
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path
from socket import EAI_AGAIN, gaierror
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "data" / "서울시 따릉이대여소 마스터 정보.csv"
BASE = "http://openapi.seoul.go.kr:8088"
BIKE_LIST_PAGE_SIZE = 1000
BIKE_LIST_MAX_PAGES = 20
logger = logging.getLogger(__name__)


class FeedError(RuntimeError):
    """The feed did not establish a complete, usable response."""

    def __init__(
        self, message: str, *, retryable: bool = False, rate_limited: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.retry_after = retry_after


class PageCountChanged(FeedError):
    """A paginated response must be discarded and fetched again from page one."""

    def __init__(self, page_start: int, expected: int, reported: int):
        super().__init__("페이지 조회 도중 전체 건수 변경: 불완전 수집으로 처리", retryable=True)
        self.page_start = page_start
        self.expected = expected
        self.reported = reported


def now_kst() -> datetime:
    return datetime.now(KST)


def load_key() -> str:
    key = os.getenv("SEOUL_OPENAPI_KEY", "").strip()
    secrets = ROOT / ".streamlit" / "secrets.toml"
    if not key and secrets.exists():
        with secrets.open("rb") as f:
            key = str(tomllib.load(f).get("SEOUL_OPENAPI_KEY", "")).strip()
    return key or getpass.getpass("서울시 API 인증키: ").strip()


def request_json(url: str) -> dict:
    # The key is in the documented URL: never log the URL or exception string.
    try:
        with urlopen(url, timeout=30) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            status = exc.code
            delay = _retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
        raise FeedError(
            f"API HTTP 오류 ({status})",
            retryable=status in {408, 429, 500, 502, 503, 504},
            rate_limited=status == 429,
            retry_after=delay,
        ) from None
    except (URLError, OSError, IncompleteRead) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        retryable = isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead)) or (
            isinstance(reason, gaierror) and reason.errno == EAI_AGAIN
        )
        raise FeedError(
            "API 연결 실패 (URL 및 인증키 비공개)", retryable=retryable
        ) from None
    except Exception:
        raise FeedError("API 연결 또는 응답 파싱 실패 (URL 및 인증키 비공개)") from None
    if not isinstance(result, dict):
        raise FeedError("API 응답이 JSON 객체가 아닙니다.")
    return result


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass
class Batch:
    rows: list[dict]
    reported_count: int
    no_rows: bool
    observed_at: datetime


def fetch_all(
    key: str,
    service: str,
    response_name: str,
    args: tuple[str, ...] = (),
    *,
    page_size: int = 1000,
    getter: Callable[[str], dict] = request_json,
) -> Batch:
    if not key or not 1 <= page_size <= 1000:
        raise ValueError("인증키와 페이지 크기를 확인하세요.")
    rows: list[dict] = []
    expected = None
    for start in range(1, page_size * 100 + 1, page_size):
        end = start + page_size - 1
        suffix = "/".join(quote(a, safe="") for a in args)
        url = f"{BASE}/{quote(key, safe='')}/json/{service}/{start}/{end}"
        if suffix:
            url += "/" + suffix
        payload = getter(url)
        service_data = payload.get(response_name, payload)
        if not isinstance(service_data, dict):
            raise FeedError("API 응답 구조 불일치")
        status = service_data.get("RESULT", {})
        code = status.get("CODE") if isinstance(status, dict) else None
        if code == "INFO-200" and start == 1:
            return Batch([], 0, True, now_kst())
        if code != "INFO-000":
            # No arbitrary upstream message: may contain sensitive request details.
            safe_code = code if code in [
                "INFO-200", "ERROR-300", "ERROR-301", "ERROR-310", "ERROR-331", "ERROR-332",
                "ERROR-333", "ERROR-334", "ERROR-335", "ERROR-336", "ERROR-500", "ERROR-600", "ERROR-601",
            ] else "기타"
            raise FeedError(
                f"API 정상 응답이 아님 ({safe_code})",
                retryable=safe_code in {"ERROR-500", "ERROR-600"},
            )
        try:
            total = int(service_data["list_total_count"])
        except (KeyError, ValueError, TypeError):
            raise FeedError("전체 건수를 확인할 수 없습니다.") from None
        if total < 0:
            raise FeedError("전체 건수가 음수입니다.")
        if expected is None:
            expected = total
        if expected != total:
            raise PageCountChanged(start, expected, total)
        page = service_data.get("row", [])
        if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
            raise FeedError("데이터 행 형식 불일치")
        if len(page) != min(page_size, max(0, total - start + 1)):
            raise FeedError("응답 페이지 행 수와 전체 건수가 일치하지 않습니다.")
        rows.extend(page)
        if len(rows) == total:
            return Batch(rows, total, total == 0, now_kst())
    raise FeedError("페이지 제한으로 전체 수집 미완료")


@dataclass(frozen=True)
class BikeStockSnapshot:
    observed_at: datetime
    page_sizes: tuple[int, ...]
    unique_station_count: int
    duplicate_rows: int
    duplicate_station_ids: tuple[str, ...]
    conflicting_station_ids: tuple[str, ...]
    invalid_rows: int
    stocks: dict[str, int]
    unconfirmed_station_ids: tuple[str, ...]

    def matched_rows(self) -> list[tuple[datetime, str, int]]:
        return [(self.observed_at, station_id, count) for station_id, count in self.stocks.items()]


def fetch_bike_stock_snapshot(
    key: str,
    station_ids: set[str],
    *,
    max_pages: int = BIKE_LIST_MAX_PAGES,
    getter: Callable[[str], dict] = request_json,
    history_at: datetime | None = None,
) -> BikeStockSnapshot:
    """Collect a current or hourly historical Seoul stock snapshot."""
    if not key or isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("인증키와 1 이상의 페이지 상한을 지정하세요.")

    seen: set[str] = set()
    counts: dict[str, set[int]] = {}
    duplicate_ids: set[str] = set()
    duplicates = invalid = 0
    page_sizes: list[int] = []
    service_name, response_name, suffix = "bikeList", "rentBikeStatus", ""
    if history_at is not None:
        if history_at.utcoffset() is None:
            raise ValueError("과거 재고 기준 시각에 시간대가 필요합니다.")
        history_at = history_at.astimezone(KST)
        if history_at.minute or history_at.second or history_at.microsecond:
            raise ValueError("과거 재고는 KST 정각을 지정하세요.")
        service_name, response_name, suffix = "bikeListHist", "getStationListHist", f"/{history_at:%Y%m%d%H}/"
    endpoint = f"{BASE}/{quote(key, safe='')}/json/{service_name}"
    for page_no in range(1, max_pages + 1):
        end = page_no * BIKE_LIST_PAGE_SIZE
        start = end - BIKE_LIST_PAGE_SIZE + 1
        try:
            payload = getter(f"{endpoint}/{start}/{end}{suffix}")
        except FeedError as exc:
            raise FeedError(f"{service_name} {page_no}페이지 호출 실패: {exc}", retryable=exc.retryable,
                            rate_limited=exc.rate_limited, retry_after=exc.retry_after) from None
        if not isinstance(payload, dict):
            raise FeedError(f"{service_name} {page_no}페이지 응답 형식 불일치")
        service = payload.get(response_name, payload)
        status = service.get("RESULT") if isinstance(service, dict) else None
        code = status.get("CODE") if isinstance(status, dict) else None
        if history_at is not None and code == "INFO-200" and page_no == 1:
            break
        if code != "INFO-000":
            # INFO-200 is ambiguous after a full page: only a normal short
            # page establishes that a snapshot is complete.
            safe_code = code if isinstance(code, str) and re.fullmatch(r"(INFO|ERROR)-\d{3}", code) else "기타"
            raise FeedError(f"{service_name} {page_no}페이지 정상 응답 아님 ({safe_code})")
        page = service.get("row")
        if not isinstance(page, list) or len(page) > BIKE_LIST_PAGE_SIZE or not all(isinstance(row, dict) for row in page):
            raise FeedError(f"{service_name} {page_no}페이지 행 형식 또는 페이지 크기 불일치")
        # bikeList reports the count for this page, rather than the citywide total.
        # Check it against the returned rows, but use the row count to terminate.
        reported = str(service.get("list_total_count", "")).strip()
        if not reported.isascii() or not reported.isdecimal() or int(reported) != len(page):
            raise FeedError(f"{service_name} {page_no}페이지 보고 건수와 수집 건수 불일치")

        page_sizes.append(len(page))
        seen_before = len(seen)
        duplicates_before = duplicates
        for row in page:
            if history_at is not None and str(row.get("stationDt", "")).strip() != f"{history_at:%Y%m%d%H}":
                raise FeedError("bikeListHist 응답 시각이 요청한 시간대와 다릅니다.")
            station = str(row.get("stationId") or "").strip()
            if not station:
                invalid += 1
                continue
            if station in seen:
                duplicates += 1
                duplicate_ids.add(station)
            seen.add(station)
            count = str(row.get("parkingBikeTotCnt", "")).strip()
            if count.isascii() and count.isdecimal():
                counts.setdefault(station, set()).add(int(count))
            else:
                invalid += 1

        if duplicates > duplicates_before:
            logger.warning("%s %d페이지 중복 행 %d건", service_name, page_no, duplicates - duplicates_before)
        if len(page) == BIKE_LIST_PAGE_SIZE and len(seen) == seen_before:
            raise FeedError(f"{service_name} {page_no}페이지 신규 정류소가 없어 수집을 중단합니다.")
        if len(page) < BIKE_LIST_PAGE_SIZE:
            break
    else:
        raise FeedError(f"{service_name} 페이지 상한({max_pages})에 도달해 수집을 완료하지 못했습니다.")

    conflicts = sorted(station for station, values in counts.items() if len(values) > 1)
    if conflicts:
        logger.warning("%s 재고 수량 충돌 %d개 정류소를 미확인으로 처리", service_name, len(conflicts))
    stocks = {
        station: next(iter(counts[station]))
        for station in sorted(station_ids & counts.keys())
        if len(counts[station]) == 1
    }
    return BikeStockSnapshot(
        history_at if history_at is not None else now_kst(), tuple(page_sizes), len(seen), duplicates, tuple(sorted(duplicate_ids)),
        tuple(conflicts), invalid, stocks, tuple(sorted(station_ids - stocks.keys())),
    )


def parse_time(value: object) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(value))
        return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)
    except (TypeError, ValueError):
        return None


def load_gangseo_ids(path: Path = MASTER) -> set[str]:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            with path.open(encoding=encoding, newline="") as f:
                rows = list(csv.DictReader(f))
            break
        except UnicodeDecodeError:
            continue
    else:
        raise FeedError("정류소 마스터 인코딩을 확인하세요.")
    result = set()
    for r in rows:
        if "강서구" not in r.get("주소1", ""):
            continue
        try:
            lat, lon = float(r.get("위도", "")), float(r.get("경도", ""))
            valid = math.isfinite(lat) and math.isfinite(lon) and lat != 0 and lon != 0
        except (ValueError, TypeError):
            valid = False
        if valid and r.get("대여소_ID", "").strip():
            result.add(r["대여소_ID"].strip())
    if not result:
        raise FeedError("마스터에서 대상 정류소를 찾지 못했습니다.")
    return result


def summarize_rent(batch: Batch, slot: datetime, target: set[str]) -> tuple[dict, set[tuple]]:
    """Return aggregate evidence and private in-memory keys used only to compare polls."""
    seen = set()
    duplicate = wrong_slot = invalid_time = complete = unfinished = 0
    internal = outbound = inbound = external = 0
    rents, returns = [], []
    for row in batch.rows:
        rt = parse_time(row.get("RENT_DT"))
        et = parse_time(row.get("RTN_DT"))
        origin = str(row.get("RENT_STATION_ID", "")).strip()
        dest = str(row.get("RETURN_STATION_ID", "")).strip()
        identifier = str(row.get("BIKE_ID", "")).strip()
        key = (identifier, rt, origin)
        if not identifier or not rt or not origin:
            invalid_time += 1
            continue
        if rt.replace(minute=0, second=0, microsecond=0) != slot:
            wrong_slot += 1
            continue
        if key in seen:
            duplicate += 1
            continue
        seen.add(key)
        rents.append(rt)
        if et is None or not dest or dest == "X":
            unfinished += 1
            continue
        if et < rt:
            invalid_time += 1
            continue
        complete += 1
        returns.append(et)
        if origin in target and dest in target:
            internal += 1
        elif origin in target:
            outbound += 1
        elif dest in target:
            inbound += 1
        else:
            external += 1
    if duplicate or wrong_slot or invalid_time:
        quality = "검토 필요"
    else:
        quality = "반환 범위 검증 완료 (확정 집계 아님)"
    return {
        "대여 기준 시간": slot.isoformat(),
        "조회 시각": batch.observed_at.isoformat(),
        "API 보고 건수": batch.reported_count,
        "수집 건수": len(batch.rows),
        "조회 결과 없음": batch.no_rows,
        "고유 대여 이력": len(seen),
        "반납 확인": complete,
        "반납 정보 미확인": unfinished,
        "중복": duplicate,
        "요청 시간 외 대여": wrong_slot,
        "식별자 또는 시간 검토": invalid_time,
        "강서구 내부 이동": internal,
        "강서구 출발 외부 도착": outbound,
        "외부 출발 강서구 도착": inbound,
        "그 외": external,
        "최신 대여": max(rents).isoformat() if rents else None,
        "최신 반납": max(returns).isoformat() if returns else None,
        "품질": quality,
    }, seen


def summarize_stock(batch: Batch, target: set[str]) -> dict:
    stocks: dict[str, int] = {}
    duplicates = invalid = 0
    for row in batch.rows:
        station = str(row.get("stationId", "")).strip()
        try:
            count = int(row["parkingBikeTotCnt"])
        except (ValueError, TypeError, KeyError):
            invalid += 1
            continue
        if not station or count < 0:
            invalid += 1
            continue
        if station in stocks:
            duplicates += 1
            continue
        stocks[station] = count
    matched = target.intersection(stocks)
    return {
        "조회 시각": batch.observed_at.isoformat(),
        "API 보고 건수": batch.reported_count,
        "수집 건수": len(batch.rows),
        "마스터 대상 정류소": len(target),
        "정상 재고 확인 정류소": len(matched),
        "재고 미확인 정류소": len(target - matched),
        "확인된 대상 재고 합계": sum(stocks[s] for s in matched),
        "중복": duplicates,
        "잘못된 값": invalid,
        "주의": "수집 시각이지 원천 갱신 시각은 아님; 미확인 정류소는 0대가 아님",
    }


def run_probe(key: str, target: set[str], hours: int, repeat: int, interval: int) -> None:
    end = now_kst().replace(minute=0, second=0, microsecond=0)
    slots = [end - timedelta(hours=i) for i in reversed(range(hours))]
    previous: dict[datetime, set[tuple]] = {}
    for poll in range(repeat):
        print(f"\n[{poll + 1}/{repeat}] {now_kst().isoformat()}", flush=True)
        for slot in slots:
            try:
                batch = fetch_all(key, "tbCycleRentData", "rentData", (slot.strftime("%Y-%m-%d"), str(slot.hour)))
                result, seen = summarize_rent(batch, slot, target)
                if slot in previous:
                    result["이전 조회 대비 신규 확인"] = len(seen - previous[slot])
                    result["이전 조회 대비 사라진 이력"] = len(previous[slot] - seen)
                previous[slot] = seen
                print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            except FeedError as exc:
                print(f"{slot.isoformat()}: {exc}", flush=True)
        try:
            stock = fetch_bike_stock_snapshot(key, target)
            print(json.dumps({
                "조회 시각": stock.observed_at.isoformat(),
                "페이지별 수집 건수": stock.page_sizes,
                "전체 고유 정류소": stock.unique_station_count,
                "마스터 대상 정류소": len(target),
                "정상 재고 확인 정류소": len(stock.stocks),
                "재고 미확인 정류소": len(stock.unconfirmed_station_ids),
                "확인된 대상 재고 합계": sum(stock.stocks.values()),
                "중복": stock.duplicate_rows,
                "잘못된 값": stock.invalid_rows,
                "주의": "수집 시각 기준. 재고 미확인 정류소는 미확인으로 표시.",
            }, ensure_ascii=False, indent=2), flush=True)
        except FeedError as exc:
            print(f"재고 조회: {exc}", flush=True)
        if poll + 1 < repeat:
            time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=4)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--master", type=Path, default=MASTER)
    args = parser.parse_args()
    if not 1 <= args.hours <= 24 or not 1 <= args.repeat <= 12 or args.interval < 60:
        parser.error("hours 1~24, repeat 1~12, interval 60초 이상")
    key = load_key()
    if not key:
        parser.error("API 인증키가 필요합니다.")
    run_probe(key, load_gangseo_ids(args.master), args.hours, args.repeat, args.interval)


if __name__ == "__main__":
    main()
