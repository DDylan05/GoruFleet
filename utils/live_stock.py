"""Independent bikeList collection using the existing stock snapshot table."""
from datetime import datetime

from utils.live_data_probe import BIKE_LIST_MAX_PAGES, fetch_bike_stock_snapshot, load_gangseo_ids
from utils.live_operations import (
    LiveOperationsError,
    load_neon_database_url,
    load_seoul_api_key,
    save_stock_snapshot,
)


def fetch_gangseo_stock(
    api_key: str, station_ids: set[str], *, max_pages: int = BIKE_LIST_MAX_PAGES,
) -> tuple[datetime, list[tuple[datetime, str, int]]]:
    snapshot = fetch_bike_stock_snapshot(api_key, station_ids, max_pages=max_pages)
    if not snapshot.stocks:
        raise LiveOperationsError("bikeList에서 유효한 강서구 재고를 확인하지 못했습니다.")
    return snapshot.observed_at, snapshot.matched_rows()


def main() -> None:
    database_url = load_neon_database_url()
    station_ids = load_gangseo_ids()
    observed_at, rows = fetch_gangseo_stock(load_seoul_api_key(), station_ids)
    save_stock_snapshot(observed_at, rows, database_url)
    print(f"재고 수집 {observed_at.isoformat()} | 확인 {len(rows)}/{len(station_ids)}개")


if __name__ == "__main__":
    main()
