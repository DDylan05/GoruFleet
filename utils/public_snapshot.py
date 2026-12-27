"""Session-scoped public mode and read-only access to the packaged analysis."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import json

import pandas as pd
import streamlit as st

BUNDLE = Path(__file__).resolve().parents[1] / "public_demo" / "analysis.zip"


def public_mode():
    return st.session_state.get("_public_demo", False)


@st.cache_data(show_spinner=False)
def manifest():
    with ZipFile(BUNDLE) as bundle:
        return json.loads(bundle.read("manifest.json"))


@st.cache_data(show_spinner=False)
def table(name):
    with ZipFile(BUNDLE) as bundle:
        return pd.read_parquet(BytesIO(bundle.read(name + ".parquet")))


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
        return LiveAnalysisView(analysis, analysis.prepared_at, None)
