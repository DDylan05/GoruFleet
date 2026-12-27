"""Read Gangseo AWS observations and KMA village forecasts without database access."""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from time import sleep
from typing import Iterable, Literal, Mapping
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from utils.live_data_probe import KST, _retry_after_seconds
from utils.project_secrets import load_secret

AWS_URL = "https://apihub.kma.go.kr/api/typ01/url/awsh.php"
FORECAST_URL = "https://apihub.kma.go.kr/api/typ02/openApi/VilageFcstInfoService_2.0/getVilageFcst"
AWS_STATION = 404
AWS_HOURLY_FIELDS = {"TM", "STN", "TA", "WD", "WS", "RN_DAY", "RN_HR1", "HM", "PA", "PS"}
FORECAST_GRID = (57, 127)
ISSUE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)
RainfallLabel = Literal["start", "end"]
HOUR = timedelta(hours=1)
MISSING = {"", "-", "--", "null", "none", "nan", "na", "n/a", "결측", "자료없음", "미관측"}
SENTINELS = {-99, -99.9, -999, -999.9, -9999}
NUM = r"\d+(?:\.\d+)?"


class WeatherError(RuntimeError):
    """Safe error text for operator logs. It must not contain a request URL or key."""


@dataclass(frozen=True)
class Amount:
    raw: str | None
    kind: str
    value: float | None = None
    lower: float | None = None
    upper: float | None = None


@dataclass(frozen=True)
class WeatherHour:
    target_at: datetime
    received_at: datetime | None
    temperature_c: float | None
    wind_m_s: float | None
    humidity_pct: float | None
    precipitation: Amount
    rain_start_at: datetime | None
    rain_end_at: datetime | None
    quality: tuple[str, ...]
    raw: dict
    station_id: int | None = None
    grid: tuple[int, int] | None = None
    issued_at: datetime | None = None
    snowfall: Amount | None = None
    precipitation_probability: float | None = None
    precipitation_type: int | None = None

    @property
    def usable(self) -> bool:
        return (any(value is not None for value in (self.temperature_c, self.wind_m_s, self.humidity_pct))
                or self.precipitation.value is not None
                and self.rain_start_at is not None and self.rain_end_at is not None)

    @property
    def complete(self) -> bool:
        return all(value is not None for value in (
            self.temperature_c, self.wind_m_s, self.humidity_pct, self.precipitation.value,
            self.rain_start_at, self.rain_end_at,
        ))


def load_kma_api_key() -> str:
    key = load_secret("KMA_API_KEY", "weather_api_key")
    if not key:
        raise WeatherError("KMA_API_KEY 환경 변수 또는 .streamlit/secrets.toml의 weather_api_key가 필요합니다.")
    return key


def _text(value: object) -> str | None:
    return None if value is None else str(value).strip()


def _number(raw: object, minimum: float, maximum: float) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    if isfinite(value) and value not in SENTINELS and minimum <= value <= maximum:
        return value
    return None


def _parse_amount(value: object, unit: str, dry: str) -> Amount:
    raw = _text(value)
    text = re.sub(r"\s+", "", (raw or "").lower())
    text = text.replace("㎜", "mm").replace("㎝", "cm")
    try:
        sentinel = float(text) in SENTINELS
    except ValueError:
        sentinel = False
    if text in MISSING or sentinel:
        return Amount(raw, "missing")
    if text == dry:
        return Amount(raw, "none", 0.0, 0.0, 0.0)
    if text in {"흔적", "미량", "trace"}:
        return Amount(raw, "trace")

    if match := re.fullmatch(rf"({NUM})(?:{unit})?", text):
        amount = _number(match[1], 0, float("inf"))
        if amount is not None:
            return Amount(raw, "none" if amount == 0 else "exact", amount, amount, amount)
    if match := re.fullmatch(rf"({NUM})(?:{unit})?[~∼〜–—-]({NUM})(?:{unit})?", text):
        low = _number(match[1], 0, float("inf"))
        high = _number(match[2], 0, float("inf"))
        if low is not None and high is not None and low < high:
            return Amount(raw, "range", low + (high - low) / 2, low, high)
    if match := re.fullmatch(rf"([<>≤≥]=?)?({NUM})(?:{unit})?(미만|이하|이상|초과)?", text):
        prefix, number, suffix = match.groups()
        amount = _number(number, 0, float("inf"))
        if bool(prefix) != bool(suffix) and amount is not None:
            limits = {"<": "below", "미만": "below", "<=": "at_most", "≤": "at_most", "이하": "at_most",
                      ">": "above", "초과": "above", ">=": "at_least", "≥": "at_least", "이상": "at_least"}
            kind = limits.get(prefix or suffix)
            if kind in {"below", "at_most"}:
                return Amount(raw, kind, amount / 2, 0.0, amount)
            if kind in {"above", "at_least"}:
                return Amount(raw, kind, amount, amount, None)
    # Far-range forecasts may use qualitative descriptions. Keep the source text.
    return Amount(raw, "unknown")


def parse_precipitation(value: object) -> Amount:
    return _parse_amount(value, "mm", "강수없음")


def kst_hour(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("시각에는 시간대가 필요합니다.")
    local = value.astimezone(KST)
    if local.minute or local.second or local.microsecond:
        raise ValueError("KST 정각을 지정해 주세요.")
    return local


def latest_forecast_issue(as_of: datetime, *, delay: timedelta = timedelta(minutes=15)) -> datetime:
    """Choose a published cycle after a configurable initial polling delay."""
    if as_of.tzinfo is None or as_of.utcoffset() is None or delay < timedelta(0):
        raise ValueError("시간대가 있는 예측 기준 시각과 0 이상의 지연을 지정하세요.")
    ready = as_of.astimezone(KST) - delay
    day = ready.replace(hour=0, minute=0, second=0, microsecond=0)
    return max(
        day - timedelta(days=offset) + timedelta(hours=hour)
        for offset in (0, 1) for hour in ISSUE_HOURS
        if day - timedelta(days=offset) + timedelta(hours=hour) <= ready
    )


def _source_hour(day: object, hour: object) -> datetime:
    date_text, clock = str(day), str(hour).zfill(4)
    if not re.fullmatch(r"\d{8}", date_text) or not re.fullmatch(r"\d{4}", clock):
        raise WeatherError("기상청 응답 시각 형식이 올바르지 않습니다.")
    try:
        midnight = datetime.strptime(date_text, "%Y%m%d").replace(tzinfo=KST)
        if clock == "2400":
            return midnight + timedelta(days=1)
        if not 0 <= int(clock[:2]) < 24 or clock[2:] != "00":
            raise ValueError
        return midnight + timedelta(hours=int(clock[:2]))
    except ValueError:
        raise WeatherError("기상청 응답에 유효하지 않은 정시 시각이 있습니다.") from None


def parse_aws_hour(text: str, observed_at: datetime, received_at: datetime, *, station_id: int = AWS_STATION) -> WeatherHour:
    """Read the compact hourly schema or check the explicit accumulation offset."""
    observed_at = kst_hour(observed_at)
    header = None
    matches = []
    required = {"TM", "STN", "TA", "WS", "HM", "RN_HR1"}
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line:
            continue
        tokens = next(csv.reader([line.lstrip("# ")])) if "," in line else line.lstrip("# ").split()
        tokens = [token.strip() for token in tokens]
        if line.startswith("#") or not tokens[0].isdigit():
            names = [token.split("(")[0].upper() for token in tokens]
            names = ["TM" if name in {"YYYYMMDDHHMI", "YYMMDDHHMI"} else name for name in names]
            if required.issubset(names):
                header = names
            continue
        if header is None:
            raise WeatherError("AWS 정시 응답의 필드명을 확인할 수 없습니다.")
        if len(tokens) != len(header):
            raise WeatherError("AWS 정시 응답 열 수가 필드명과 다릅니다.")
        row = dict(zip(header, tokens))
        if row["STN"] != str(station_id):
            continue
        stamp = row["TM"]
        if len(stamp) == 10:  # Some AWS headers use a two-digit year.
            stamp = str(observed_at.year)[:2] + stamp
        if len(stamp) != 12 or _source_hour(stamp[:8], stamp[8:]) != observed_at:
            raise WeatherError("AWS 응답 시각이 요청한 정시와 다릅니다.")
        matches.append(row)
    if not matches or any(row != matches[0] for row in matches[1:]):
        raise WeatherError("AWS 정시자료가 없거나 같은 시각의 응답이 서로 다릅니다.")

    row = matches[0]
    rain = parse_precipitation(row["RN_HR1"])
    offset = _number(row.get("RN_HR1_MI"), -1440, 1440)
    # The compact awsh.php response defines RN_HR1 as the hour ending at TM.
    # The expanded rainfall response also supplies the start offset (observed as -60).
    verified_window = row.keys() == AWS_HOURLY_FIELDS or (offset is not None and abs(offset) == 60)
    temperature = _number(row["TA"], -50, 60)
    wind = _number(row["WS"], 0, 100)
    humidity = _number(row["HM"], 0, 100)
    quality = [
        name for name, value in (("temperature_unusable", temperature), ("wind_unusable", wind),
                                 ("humidity_unusable", humidity), ("precipitation_unusable", rain.value))
        if value is None
    ]
    if not verified_window:
        quality.append("rain_window_unconfirmed" if offset is None else "rain_window_mismatch")
    return WeatherHour(
        target_at=observed_at, received_at=received_at,
        temperature_c=temperature, wind_m_s=wind, humidity_pct=humidity, precipitation=rain,
        rain_start_at=observed_at - HOUR if verified_window else None,
        rain_end_at=observed_at if verified_window else None,
        quality=tuple(quality), raw=row, station_id=station_id,
    )


def parse_forecast_items(
    items: Iterable[Mapping],
    issued_at: datetime,
    target_start: datetime,
    *,
    hours: int = 24,
    rainfall_label: RainfallLabel,
    grid: tuple[int, int] = FORECAST_GRID,
    received_at: datetime | None = None,
) -> list[WeatherHour]:
    """Align times to demand-hour starts and preserve missing/qualitative weather."""
    issued_at, target_start = kst_hour(issued_at), kst_hour(target_start)
    if rainfall_label not in {"start", "end"}:
        raise ValueError("예보 PCP의 1시간 구간 표기는 start 또는 end로 지정하세요.")
    if not 1 <= hours <= 24 or target_start < issued_at or issued_at.hour not in ISSUE_HOURS:
        raise ValueError("단기예보 발표시각 또는 24시간 이내 대상 범위를 확인하세요.")
    if received_at is not None and (received_at.tzinfo is None or received_at < issued_at):
        raise ValueError("예보 수신 시각은 발표 이후의 시간대 포함 시각이어야 합니다.")

    start_offset = HOUR if rainfall_label == "end" else timedelta(0)
    targets = [target_start + i * HOUR for i in range(hours)]
    expected = set(targets) | {target + start_offset for target in targets}
    by_hour: dict[datetime, dict[str, str | None]] = {}
    for item in items:
        try:
            item_issue = _source_hour(item["baseDate"], item["baseTime"])
            target = _source_hour(item["fcstDate"], item["fcstTime"])
            item_grid = int(item["nx"]), int(item["ny"])
            category, value = str(item["category"]), _text(item.get("fcstValue"))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise WeatherError("단기예보 행에 필수 필드가 누락되었거나 잘못되었습니다.") from None
        if item_issue != issued_at or item_grid != grid or target < issued_at:
            raise WeatherError("단기예보 응답의 발표 시각, 격자 또는 대상 시각이 요청과 다릅니다.")
        if target not in expected:
            continue
        values = by_hour.setdefault(target, {})
        if category in values and values[category] != value:
            raise WeatherError("같은 예보 시각·항목의 값이 서로 다릅니다.")
        values[category] = value

    if not set(targets).intersection(by_hour):
        raise WeatherError("요청 시간대의 단기예보가 없습니다.")
    rows = []
    for target in targets:
        values = by_hour.get(target, {})
        rain_label_at = target + start_offset
        amounts = by_hour.get(rain_label_at, {})
        rain = parse_precipitation(amounts.get("PCP"))
        snow = _parse_amount(amounts.get("SNO"), "cm", "적설없음")
        temperature = _number(values.get("TMP"), -50, 60)
        wind = _number(values.get("WSD"), 0, 100)
        humidity = _number(values.get("REH"), 0, 100)
        probability = _number(values.get("POP"), 0, 100)
        rain_type = _number(values.get("PTY"), 0, 9)
        verified_window = "PCP" in amounts and rain.value is not None
        quality = tuple(
            name for name, value in (("temperature_unusable", temperature), ("wind_unusable", wind),
                                     ("humidity_unusable", humidity), ("precipitation_unusable", rain.value))
            if value is None
        )
        rows.append(WeatherHour(
            target_at=target, received_at=received_at, issued_at=issued_at, grid=grid,
            temperature_c=temperature, wind_m_s=wind, humidity_pct=humidity, precipitation=rain,
            snowfall=snow, precipitation_probability=probability,
            precipitation_type=int(rain_type) if rain_type is not None and rain_type.is_integer() else None,
            rain_start_at=target if verified_window else None,
            rain_end_at=target + HOUR if verified_window else None,
            quality=quality, raw={"target": values, "rain_source_at": rain_label_at.isoformat(),
                                  "rainfall_label": rainfall_label, "PCP": rain.raw, "SNO": snow.raw},
        ))
    return rows


def _get_text(endpoint: str, params: dict, api_key: str) -> tuple[str, datetime]:
    """Retry temporary failures without disclosing the authenticated URL."""
    if not api_key.strip():
        raise WeatherError("기상청 인증키가 필요합니다.")
    url = f"{endpoint}?{urlencode({**params, 'authKey': api_key.strip()})}"
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            with urlopen(url, timeout=12) as response:
                data = response.read()
            received_at = datetime.now(timezone.utc)
            try:
                return data.decode("utf-8-sig"), received_at
            except UnicodeDecodeError:
                try:
                    return data.decode("cp949"), received_at
                except UnicodeDecodeError:
                    raise WeatherError("기상청 응답의 문자 인코딩을 읽지 못했습니다.") from None
        except HTTPError as exc:
            with exc:
                status = exc.code
                after = _retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
            delay = max(delay, after or 0)
            if status not in {408, 429, 500, 502, 503, 504} or attempt == 2 or delay > 10:
                raise WeatherError(f"기상청 HTTP 오류 ({status})") from None
        except (OSError, IncompleteRead):
            if attempt == 2:
                raise WeatherError("기상청 연결 또는 수신 실패") from None
        sleep(delay)


def fetch_aws_hour(api_key: str, observed_at: datetime, *, station_id: int = AWS_STATION) -> WeatherHour:
    observed_at = kst_hour(observed_at)
    text, received = _get_text(AWS_URL, {
        "tm": observed_at.strftime("%Y%m%d%H%M"), "stn": station_id, "disp": 0, "help": 1,
    }, api_key)
    return parse_aws_hour(text, observed_at, received, station_id=station_id)


def fetch_forecast(
    api_key: str, issued_at: datetime, target_start: datetime, *,
    hours: int = 24, rainfall_label: RainfallLabel, grid: tuple[int, int] = FORECAST_GRID,
) -> list[WeatherHour]:
    issued_at, target_start = kst_hour(issued_at), kst_hour(target_start)
    if issued_at.hour not in ISSUE_HOURS or target_start < issued_at:
        raise ValueError("지원하는 예보 발표 시각과 대상 시작 시각을 지정하세요.")
    if rainfall_label not in {"start", "end"} or not 1 <= hours <= 24:
        raise ValueError("강수 구간과 시간 범위를 확인하세요.")
    items = []
    total = None
    page_size = 1000
    for page_no in range(1, 21):
        text, received_at = _get_text(FORECAST_URL, {
            "pageNo": page_no, "numOfRows": page_size, "dataType": "JSON",
            "base_date": issued_at.strftime("%Y%m%d"), "base_time": issued_at.strftime("%H%M"),
            "nx": grid[0], "ny": grid[1],
        }, api_key)
        try:
            response = json.loads(text)["response"]
            code = str(response["header"]["resultCode"])
            if code not in {"00", "0"}:
                safe_code = code if re.fullmatch(r"[0-9]{2,3}", code) else "기타"
                raise WeatherError(f"기상청 단기예보 응답 오류 ({safe_code})")
            body = response["body"]
            page_total, reported_page = int(body["totalCount"]), int(body["pageNo"])
            page_items = body["items"]["item"]
        except (KeyError, TypeError, ValueError):
            raise WeatherError("기상청 단기예보 JSON 응답 구조가 올바르지 않습니다.") from None
        if total is None:
            total = page_total
        expected = min(page_size, total - len(items))
        if (
            total <= 0 or total != page_total or reported_page != page_no or not isinstance(page_items, list)
            or len(page_items) != expected
        ):
            raise WeatherError("기상청 단기예보 페이지 수집이 불완전합니다.")
        items.extend(page_items)
        if len(items) == total:
            return parse_forecast_items(
                items, issued_at, target_start, hours=hours, rainfall_label=rainfall_label,
                grid=grid, received_at=received_at,
            )
    raise WeatherError("기상청 단기예보 페이지 한도를 초과했습니다.")
