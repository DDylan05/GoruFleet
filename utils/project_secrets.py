"""Load local settings for Streamlit, Jupyter and command-line jobs."""

import os
import tomllib
from pathlib import Path


SECRETS_PATH = Path(__file__).resolve().parents[1] / ".streamlit" / "secrets.toml"


def load_secret(*names: str) -> str:
    """Check environment variables first, then the project's local secrets file."""
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    try:
        with SECRETS_PATH.open("rb") as file:
            data = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    for name in names:
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""
