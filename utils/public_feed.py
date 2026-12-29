"""Read the public deployment's dedicated analysis bundle without DB credentials."""
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
import json
from threading import Lock
from time import monotonic
from zipfile import BadZipFile, ZipFile

import pandas as pd
import requests

FEED_URL = "https://raw.githubusercontent.com/DDylan05/GoruFleet/public-live-data/analysis.zip"
POLL_SECONDS = 60
MAX_DOWNLOAD = 5 * 1024 * 1024
MAX_UNPACKED = 24 * 1024 * 1024


@dataclass(frozen=True)
class FeedView:
    bundle: bytes
    prepared_at: datetime
    checked_at: datetime
    error: bool


def bundle_time(bundle):
    with ZipFile(BytesIO(bundle)) as archive:
        if archive.getinfo("manifest.json").file_size > 128 * 1024:
            raise ValueError("공개 발행 정보가 너무 큽니다.")
        metadata = json.loads(archive.read("manifest.json"))
    result = datetime.fromisoformat(metadata["prepared_at"])
    if result.tzinfo is None:
        raise ValueError("공개 발행 시각에 시간대가 필요합니다.")
    return result


class PublicFeed:
    def __init__(self, fallback):
        self.lock = Lock()
        self.checked_tick = None
        self.required = set()
        with ZipFile(BytesIO(fallback)) as archive:
            self.required.update(archive.namelist())
        self.bundle = fallback
        self.prepared_at = bundle_time(fallback)
        self.etag = None
        self.error = False
        self.checked_at = datetime.now(timezone.utc)

    def get(self):
        with self.lock:
            tick = monotonic()
            if self.checked_tick is None or tick - self.checked_tick >= POLL_SECONDS:
                self.checked_tick = tick
                self.checked_at = datetime.now(timezone.utc)
                try:
                    self._download()
                    self.error = False
                except (OSError, requests.RequestException, BadZipFile, ValueError, KeyError):
                    self.error = True
            return FeedView(self.bundle, self.prepared_at, self.checked_at, self.error)

    def _download(self):
        headers = {"If-None-Match": self.etag} if self.etag else {}
        with requests.get(FEED_URL, headers=headers, timeout=(3, 8), stream=True) as response:
            if response.status_code == 304:
                return
            response.raise_for_status()
            received = bytearray()
            for chunk in response.iter_content(64 * 1024):
                received.extend(chunk)
                if len(received) > MAX_DOWNLOAD:
                    raise ValueError("공개 발행본 다운로드 용량 초과")
            data = bytes(received)
            prepared = bundle_time(data)
            if prepared < self.prepared_at or prepared > self.checked_at:
                raise ValueError("공개 발행 시각이 유효하지 않습니다.")
            if data != self.bundle:
                self._validate(data)
            self.bundle, self.prepared_at = data, prepared
            self.etag = response.headers.get("ETag")

    def _validate(self, data):
        with ZipFile(BytesIO(data)) as archive:
            if not self.required <= set(archive.namelist()):
                raise ValueError("공개 발행본에 필요한 표가 없습니다.")
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED:
                raise ValueError("공개 발행본 압축 해제 용량 초과")
            for name in archive.namelist():
                if name.endswith(".parquet"):
                    pd.read_parquet(BytesIO(archive.read(name)))
                elif name != "manifest.json":
                    raise ValueError("지원하지 않는 공개 발행 파일")
