"""Authenticated Vercel Schedules entry point."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler

from utils.scheduled_collection import run_collection


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        secret = os.getenv("CRON_SECRET", "")
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        if not secret or not compare_digest(supplied, f"Bearer {secret}".encode("utf-8")):
            self._respond(401, {"error": "unauthorized"})
            return
        try:
            result = run_collection()
        except Exception as exc:
            result = {"status": "failed", "error": type(exc).__name__,
                      "finished_at": datetime.now(timezone.utc).isoformat()}
            status = 500
        else:
            status = 503 if result["status"] == "failed" else 200
        print(json.dumps(result, ensure_ascii=False), flush=True)
        self._respond(status, result)

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
