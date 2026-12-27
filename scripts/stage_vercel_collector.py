"""Copy only the Vercel collector and its dependencies to a fresh directory."""
import argparse
from pathlib import Path
from shutil import copy2

from utils.live_data_probe import MASTER


ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    ROOT / "vercel.json",
    ROOT / "api" / "collect_live.py",
    ROOT / "utils" / "scheduled_collection.py",
    ROOT / "utils" / "live_operations.py",
    ROOT / "utils" / "live_data_probe.py",
    ROOT / "utils" / "project_secrets.py",
    ROOT / "utils" / "weather_storage.py",
    ROOT / "utils" / "kma_weather.py",
    MASTER,
)


def stage(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    for source in SOURCES:
        target = destination / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(source, target)
    (destination / "requirements.txt").write_text("psycopg[binary]>=3.2,<4\n", encoding="utf-8")
    (destination / ".python-version").write_text("3.12\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    stage(args.destination)
    print(args.destination.resolve())


if __name__ == "__main__":
    main()
