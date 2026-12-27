from pathlib import Path
from runpy import run_path

run_path(str(Path(__file__).resolve().parents[2] / "pages" / "live_relocation.py"))
