"""Session-scoped public mode and read-only access to the packaged analysis."""
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import json

import pandas as pd
import streamlit as st

BUNDLE = Path(__file__).resolve().parents[1] / "public_demo" / "analysis.zip"


def public_mode():
    return st.session_state.get("_public_demo", False)


@st.cache_resource(show_spinner=False)
def _feed():
    from utils.public_feed import PublicFeed

    return PublicFeed(BUNDLE.read_bytes())


def pin_public_feed():
    """Keep each rendered page on one bundle, even if a poll sees a new release."""
    view = _feed().get()
    previous = st.session_state.get("_public_feed")
    st.session_state["_public_feed"] = view
    return previous is not None and previous.bundle != view.bundle


def _bundle():
    view = st.session_state.get("_public_feed")
    return BUNDLE.read_bytes() if view is None else view.bundle


@st.cache_data(show_spinner=False, max_entries=8)
def _manifest(bundle):
    with ZipFile(BytesIO(bundle)) as archive:
        return json.loads(archive.read("manifest.json"))


def manifest():
    return _manifest(_bundle())


@st.cache_data(show_spinner=False, max_entries=96)
def _table(bundle, name):
    with ZipFile(BytesIO(bundle)) as archive:
        return pd.read_parquet(BytesIO(archive.read(name + ".parquet")))


def table(name):
    return _table(_bundle(), name)


def feed_status(now):
    view = st.session_state.get("_public_feed")
    if view is None:
        return None, "공개 발행 상태 미확인"
    if view.error:
        return view.checked_at, "공개 발행본 조회에 실패했습니다."
    if now - view.prepared_at > timedelta(minutes=90):
        return view.checked_at, "새 공개 분석이 90분 이상 발행되지 않았습니다."
    return view.checked_at, None


class SnapshotStore:
    def get(self, now, *, force=False):
        from utils.live_analysis import LiveAnalysis, LiveAnalysisView

        m = manifest()
        times = {
            key: pd.Timestamp(m[key]) if m[key] else None
            for key in (
                "day",
                "reference_at",
                "prepared_at",
                "observed_at",
                "usage_at",
                "forecast_file_at",
                "demand_cutoff",
            )
        }
        frames = {
            key: table(key)
            for key in (
                "prediction",
                "forecast_weather",
                "observed_weather",
                "events",
                "source_slots",
                "latest_stock",
                "projection",
                "stations",
                "stock_history",
                "inventory_history",
                "opening_stock",
            )
        }
        responses = {}
        for stage, summary in m["responses"].items():
            response = dict(summary)
            settings = response["promotion_settings"]
            for key in ("participation_rates", "stage_rules"):
                settings[key] = {int(k): v for k, v in settings[key].items()}
            for key in (
                "promotion",
                "relocation",
                "relocation_input",
                "relocation_supply",
                "relocation_demand",
            ):
                response[key] = table(f"stage_{stage}_{key}")
            responses[int(stage)] = response
        analysis = LiveAnalysis(
            **times, **frames, responses=responses, issue=None, notes=()
        )
        checked, warning = feed_status(now)
        return LiveAnalysisView(analysis, checked or analysis.prepared_at, warning)
