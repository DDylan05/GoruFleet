"""Opt-in Vercel weather entry point. Schedule separately after validation."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler
from typing import cast

from utils.kma_weather import HOUR, KST, RainfallLabel, WeatherError, latest_forecast_issue, load_kma_api_key
from utils.live_operations import LiveOperationsError, load_neon_database_url
from utils.project_secrets import load_secret
from utils.weather_storage import collect_and_store_forecast, collect_and_store_observation


def run_collection(now: datetime | None = None) -> dict:
    label = load_secret("KMA_FORECAST_RAINFALL_LABEL")
    if label not in {"start", "end"}:
        raise WeatherError("KMA_FORECAST_RAINFALL_LABEL에 start 또는 end를 지정하세요.")
    key, database_url = load_kma_api_key(), load_neon_database_url()
    if now is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("시간대가 있는 수집 기준 시각이 필요합니다.")
    local = now.astimezone(KST) if now is not None else datetime.now(KST)
    # The delay is an initial polling configuration, subject to live verification.
    ready = local - timedelta(minutes=15)
    issue = latest_forecast_issue(local)
    observation = ready.replace(minute=0, second=0, microsecond=0)
    target = local.replace(minute=0, second=0, microsecond=0) + HOUR
    observations = {
        timestamp.isoformat(): collect_and_store_observation(database_url, key, timestamp)
        for timestamp in (observation, observation - HOUR)
    }
    forecast = collect_and_store_forecast(
        database_url, key, issue, target, hours=24, rainfall_label=cast(RainfallLabel, label),
    )
    return {"observations": observations, "forecast_issued_at": issue.isoformat(), "forecast": forecast}


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if os.getenv("WEATHER_COLLECTION_ENABLED") != "1":
            self._respond(404, {"error": "weather collection disabled"})
            return
        secret = os.getenv("CRON_SECRET", "")
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        if not secret or not compare_digest(supplied, f"Bearer {secret}".encode("utf-8")):
            self._respond(401, {"error": "unauthorized"})
            return
        try:
            result = run_collection()
        except (LiveOperationsError, WeatherError):
            self._respond(503, {"error": "weather collection configuration unavailable"})
            return
        except Exception:
            self._respond(500, {"error": "weather collection failed"})
            return
        statuses = [result["forecast"]["status"], *(row["status"] for row in result["observations"].values())]
        self._respond(503 if "failed" in statuses else 200, result)

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
