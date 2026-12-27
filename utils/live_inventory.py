"""Forecast remaining station inventory from an observed stock snapshot.

Unlike the 1.0 daily simulation, this module never re-adds earlier actual
flows to a current stock snapshot.  Forecasting starts at the observation
hour and consumes only demand predicted after that moment.
"""
from __future__ import annotations

import pandas as pd

from utils.operations_simulator import (
    apply_hourly_demand, calculate_inventory_bounds, classify_inventory_imbalance, quantize_demand,
)
from utils.promotion_simulator import (
    build_distance_candidates,
    load_current_promotion_settings,
    simulate_promotion_stage,
)
from utils.relocation_planner import assign_vehicles, match_supply_demand

KEYS = ["대여소_ID", "기준_시간대"]
DEMAND = ["대여예측건수", "반납예측건수"]
BOUNDS = ["하한재고", "상한재고"]
BOUND_EVIDENCE = ["IFI", "IFI_등급", "목표만족률(%)", "관측일수", "분포기반하한", "분포기반상한", "범위상태"]
PRIORITIES = ["부족우선순위", "초과우선순위"]
PROJECTION_COLUMNS = [
    *KEYS, "관측시작재고", "시작재고_구분", "수요반영비율", *DEMAND, "대여수요_정수", "반납량_정수",
    "예상_충족대여량", "예상_미충족대여수요", "예상종료재고", "예상수급잔액", "예상수급적자",
]
WAITING_FOR_STOCK = "새 시간대의 재고 수집을 기다리는 중입니다."
WAITING_FOR_FORECAST = "재고 관측 시간대부터 이어지는 예측을 기다리는 중입니다."


def has_contiguous_stock_forecast(prediction: pd.DataFrame, stock: pd.DataFrame, observed_at) -> bool:
    """Validate the offered forecast horizon for stations confirmed in this snapshot."""
    if pd.isna(observed_at) or stock.empty or prediction.empty:
        return False
    reference = pd.Timestamp(observed_at)
    if reference.tzinfo is not None:
        reference = reference.tz_convert("Asia/Seoul").tz_localize(None)
    relevant = prediction.loc[pd.to_datetime(prediction["기준_날짜"]).eq(reference.normalize())
                              & prediction["대여소_ID"].isin(stock["station_id"])]
    future = relevant.loc[relevant["기준_시간대"].ge(reference.hour)]
    if future.empty:
        return False
    expected_hours = int(future["기준_시간대"].max()) - reference.hour + 1
    counts = future.groupby("대여소_ID")["기준_시간대"].nunique().reindex(relevant["대여소_ID"].unique())
    return bool(counts.eq(expected_hours).all())


def project_from_observed_stock(
    prediction_df: "pd.DataFrame",
    stock_df: "pd.DataFrame",
    reference_hour: int,
    bounds_df: "pd.DataFrame | None" = None,
    *,
    remaining_fraction: float = 1.0,
) -> "pd.DataFrame":
    """Project each confirmed station from current stock through 23:00.

    ``stock_df`` must contain only confirmed observations.  Consequently a
    station missing from a snapshot does not receive an invented zero-bicycle
    forecast row. The first hour uses only the fraction remaining at observation.
    """
    required_prediction = set(KEYS + DEMAND)
    required_stock = {"station_id", "bike_count"}
    missing_prediction = required_prediction - set(prediction_df.columns)
    missing_stock = required_stock - set(stock_df.columns)
    if missing_prediction or missing_stock:
        raise ValueError(
            f"예측 또는 재고 데이터 필수 컬럼이 없습니다: {sorted(missing_prediction | missing_stock)}"
        )
    if not 0 <= int(reference_hour) <= 23:
        raise ValueError("reference_hour는 0~23 사이여야 합니다.")
    if not 0 < remaining_fraction <= 1:
        raise ValueError("남은 시간 비율은 0 초과 1 이하여야 합니다.")

    prediction = prediction_df.copy()
    prediction["대여소_ID"] = prediction["대여소_ID"].astype(str).str.strip()
    prediction["기준_시간대"] = pd.to_numeric(prediction["기준_시간대"], errors="raise").astype(int)
    prediction = prediction[prediction["기준_시간대"].ge(int(reference_hour))].copy()
    if prediction.duplicated(["대여소_ID", "기준_시간대"]).any():
        raise ValueError("정류소·시간대별 예측값은 하나여야 합니다.")

    stock = stock_df[["station_id", "bike_count"]].copy().rename(columns={"station_id": "대여소_ID", "bike_count": "관측재고"})
    stock["대여소_ID"] = stock["대여소_ID"].astype(str).str.strip()
    stock["관측재고"] = pd.to_numeric(stock["관측재고"], errors="raise")
    valid_stock = stock["관측재고"].ge(0) & stock["관측재고"].mod(1).eq(0)
    if not valid_stock.all() or stock.duplicated("대여소_ID").any():
        raise ValueError("관측 재고는 중복 없는 0 이상의 값이어야 합니다.")

    data = prediction.merge(stock, on="대여소_ID", how="inner", validate="many_to_one")
    data["수요반영비율"] = 1.0
    data.loc[data["기준_시간대"].eq(reference_hour), "수요반영비율"] = remaining_fraction
    for column in DEMAND:
        data[column] = pd.to_numeric(data[column], errors="raise") * data["수요반영비율"]
    data["대여수요_정수"] = quantize_demand(data["대여예측건수"])
    data["반납량_정수"] = quantize_demand(data["반납예측건수"])
    rows = []
    for station_id, station_data in data.sort_values(["대여소_ID", "기준_시간대"]).groupby("대여소_ID", sort=False):
        current_stock = int(station_data.iloc[0]["관측재고"])
        for expected_hour, row in enumerate(station_data.to_dict("records"), start=reference_hour):
            if row["기준_시간대"] != expected_hour:
                break  # The next hour cannot start with stock from before a forecast gap.
            rental, returns = row["대여수요_정수"], row["반납량_정수"]
            served, unmet, ending = apply_hourly_demand(current_stock, rental, returns)
            balance = current_stock - rental + returns
            rows.append({
                "대여소_ID": station_id,
                "기준_시간대": int(row["기준_시간대"]),
                "관측시작재고": current_stock,
                "시작재고_구분": "관측" if expected_hour == reference_hour else "예측",
                "수요반영비율": row["수요반영비율"],
                "대여예측건수": row["대여예측건수"],
                "반납예측건수": row["반납예측건수"],
                "대여수요_정수": rental,
                "반납량_정수": returns,
                "예상_충족대여량": served,
                "예상_미충족대여수요": unmet,
                "예상종료재고": ending,
                "예상수급잔액": balance,
                "예상수급적자": max(0, -balance),
            })
            current_stock = ending
    projected = pd.DataFrame(rows, columns=PROJECTION_COLUMNS)
    return classify_projection(projected, bounds_df)


def classify_projection(projected: pd.DataFrame, bounds_df: pd.DataFrame | None) -> pd.DataFrame:
    if projected.empty or bounds_df is None or bounds_df.empty:
        projected = projected.assign(하한재고=float("nan"), 상한재고=float("nan"))
    else:
        evidence = [column for column in BOUND_EVIDENCE if column in bounds_df]
        projected = projected.drop(columns=BOUNDS + BOUND_EVIDENCE, errors="ignore").merge(
            bounds_df[KEYS + BOUNDS + evidence], on=KEYS, how="left", validate="one_to_one"
        )
    return classify_inventory_imbalance(
        projected, closing_column="예상종료재고", valid=projected[BOUNDS].notna().all(axis=1),
        group_keys=["기준_시간대"],
    )


def forecast_inventory(
    prediction: pd.DataFrame, stock: pd.DataFrame, observed_at: pd.Timestamp
) -> pd.DataFrame:
    """Use the observation's Seoul clock to scale demand in the first hour."""
    observed_at = pd.Timestamp(observed_at)
    if observed_at.tzinfo is not None:
        observed_at = observed_at.tz_convert("Asia/Seoul")
    hour = pd.Timedelta(hours=1)
    remaining = observed_at.floor("h") + hour - observed_at
    fraction = remaining / hour
    return project_from_observed_stock(
        prediction, stock, observed_at.hour, remaining_fraction=fraction
    )


def bounds_from_history(
    projection: pd.DataFrame, history: pd.DataFrame, day: pd.Timestamp, *, report_hours: range | None = None
) -> pd.DataFrame:
    if projection.empty or history.empty:
        return pd.DataFrame(columns=KEYS + BOUNDS)
    # Use only observations before the operating day and one value per station-hour.
    prior = history.sort_values("기준시각")
    prior = prior.assign(기준시각=prior["기준시각"].dt.floor("h"))
    prior = prior.drop_duplicates(["정류소_ID", "기준시각"], keep="last")
    inventory = projection.rename(columns={"예상종료재고": "종료재고"}).assign(기준_날짜=day)
    return calculate_inventory_bounds(inventory, prior, history_reference=day, report_hours=report_hours)[KEYS + BOUNDS + BOUND_EVIDENCE]


def live_bounds_basis(projection: pd.DataFrame, opening: pd.DataFrame) -> pd.DataFrame:
    """Keep historical-only stations out of the live IFI ranking."""
    live_opening = opening[opening["대여소_ID"].isin(projection["대여소_ID"])]
    remaining = projection[~projection["대여소_ID"].isin(live_opening["대여소_ID"])]
    return pd.concat([live_opening, remaining])


def forecast_operating_day(
    prediction: pd.DataFrame, latest: pd.DataFrame, observed_at: pd.Timestamp,
    midnight: pd.DataFrame, history: pd.DataFrame, bounds: pd.DataFrame, day: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    """Build the live and 00:00 views from date-specific, model-independent forecasts."""
    prediction = prediction.loc[prediction["기준_날짜"].eq(day)]
    opening = forecast_inventory(prediction, midnight, day)
    projection = forecast_inventory(prediction, latest, observed_at if pd.notna(observed_at) else day)
    bounds_basis = "동일 날짜 운영 결과의 재고 범위"
    if bounds.empty:
        live_basis = live_bounds_basis(projection, opening)
        bounds = bounds_from_history(live_basis, history, day)
        opening_bounds = bounds_from_history(opening, history, day)
        bounds_basis = "최근 7일 재고 관측과 기존 IFI 기준의 예비 범위"
    else:
        opening_bounds = bounds
    return classify_projection(projection, bounds), classify_projection(opening, opening_bounds), bounds_basis


def _confirmed_station_locations(stations: pd.DataFrame, confirmed_station_ids: set[str]) -> pd.DataFrame:
    return stations.loc[stations["대여소_ID"].isin(confirmed_station_ids)].dropna(subset=["위도", "경도"])


def available_response_hours(
    projection: pd.DataFrame, stations: pd.DataFrame, confirmed_station_ids: set[str],
) -> list[int]:
    eligible = _confirmed_station_locations(stations, confirmed_station_ids)
    valid = projection["대여소_ID"].isin(eligible["대여소_ID"]) & projection[BOUNDS].notna().all(axis=1)
    return sorted(projection.loc[valid, "기준_시간대"].unique().tolist())


def simulate_live_response(
    projection: pd.DataFrame, stations: pd.DataFrame, day: pd.Timestamp, stage: int, hour: int,
    *, confirmed_station_ids: set[str],
) -> dict:
    """Run promotion and relocation only for stations confirmed in the latest snapshot."""
    station_data = _confirmed_station_locations(stations, confirmed_station_ids)
    eligible = projection["대여소_ID"].isin(station_data["대여소_ID"])
    inputs = projection.loc[eligible & projection["기준_시간대"].le(hour)].rename(
        columns={"관측시작재고": "시작재고"}
    ).assign(기준_날짜=day)
    station_data = station_data[station_data["대여소_ID"].isin(inputs["대여소_ID"])]
    target_hour = inputs["기준_시간대"].eq(hour)
    if not inputs.loc[target_hour, BOUNDS].notna().all(axis=1).any():
        raise ValueError("선택 시간대에 대응안을 계산할 정류소가 없습니다.")

    settings = load_current_promotion_settings()
    pairs = build_distance_candidates(
        station_data,
        min_distance_km=settings["min_distance_km"],
        max_distance_km=settings["max_distance_km"],
    )
    scenario, transfers = simulate_promotion_stage(inputs, pairs, stage=stage, promotion_settings=settings)
    hour_result = scenario[scenario["기준_시간대"].eq(hour)]
    relocation, supply, demand = match_supply_demand(hour_result, station_data)
    baseline = inputs.loc[target_hour]
    return {
        "promotion_settings": settings,
        "promotion": transfers[pd.to_datetime(transfers["기준시각"]).dt.hour.eq(hour)],
        "relocation": assign_vehicles(relocation),
        "relocation_supply": supply,
        "relocation_demand": demand,
        "relocation_input": hour_result,
        "baseline_shortage": int((baseline["하한재고"] - baseline["예상종료재고"]).clip(lower=0).sum()),
        "after_promotion": int(hour_result["부족량_조치후"].sum()),
        "after_relocation": int(demand["잔여부족량"].sum()) if not demand.empty else 0,
    }
