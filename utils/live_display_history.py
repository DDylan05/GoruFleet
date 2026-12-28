"""Read existing forecast vintages and stock evidence for the live charts."""
from datetime import datetime

import pandas as pd

from utils import demand_predictor
from utils.live_dashboard_data import day_inventory
from utils.live_data_probe import KST
from utils.live_inventory import (
    BOUND_EVIDENCE, BOUNDS, DEMAND, KEYS, bounds_from_history, forecast_inventory, forecast_operating_day,
    live_bounds_basis,
)
from utils.live_refresh import Publication, read_published_inputs, refresh_root
from utils.operations_simulator import load_prediction_data


def previous_generations(publication, day, cutoff):
    if publication is None:
        return []
    generations = []
    for folder in refresh_root().glob(f"*-*-{day:%Y%m%d}*"):
        owner, run_id, stamp = folder.name.rsplit("-", 2)
        owners = {f"run-{publication.database_target}"} if publication.database_target else {"run", "run-local"}
        owners.add(f"stock-{publication.database_target or 'local'}")
        if folder == publication.folder or owner not in owners or not run_id.isdecimal():
            continue
        try:
            generated = datetime.strptime(stamp, "%Y%m%d%H%M%S%f").replace(tzinfo=KST)
        except ValueError:
            continue
        if generated < cutoff:
            generations.append((generated, int(run_id), folder))
    return sorted(generations, key=lambda item: (item[0], item[2].name.startswith("run-")))


def read_forecast_record(path, day, cutoff):
    """Join a stored prediction with its original availability timestamps."""
    try:
        demand = load_prediction_data(path)
        fields = ["기준_날짜", *KEYS, "target_at", "as_of", "weather_issued_at", "weather_received_at", "기온", "강수량"]
        audit = pd.read_csv(path.with_name(f"{path.stem}_audit.csv"), usecols=lambda name: name in fields or name in {"forecast_origin", "강수확률", "풍속", "습도"}, encoding="utf-8-sig",
                            dtype={"대여소_ID": "string"})
        audit["기준_날짜"] = pd.to_datetime(audit["기준_날짜"], errors="coerce")
        for name in ("target_at", "as_of", "weather_issued_at", "weather_received_at"):
            audit[name] = pd.to_datetime(audit[name], format="mixed", utc=True, errors="coerce").dt.tz_convert(KST)
        audit["기준_시간대"] = pd.to_numeric(audit["기준_시간대"], errors="coerce")
        target = day.tz_localize(KST) + pd.to_timedelta(audit["기준_시간대"], unit="h")
        eligible = (audit["기준_날짜"].eq(day) & audit["target_at"].eq(target) & audit["as_of"].le(cutoff)
                    & audit["as_of"].lt(target + pd.Timedelta(hours=1)))
        return demand.merge(audit.loc[eligible], on=["기준_날짜", *KEYS], validate="one_to_one")
    except (OSError, ValueError, KeyError):
        return pd.DataFrame()


def rolling_chart_forecast(analysis):
    """Exclude baseline rows reused by stock-only publications from the rolling series."""
    prediction = analysis.prediction
    publication = analysis.publication
    if publication is None or not publication.folder.name.startswith("stock-"):
        return prediction
    path = publication.forecast_path
    try:
        audit = pd.read_csv(path.with_name(f"{path.stem}_audit.csv"),
                            usecols=[*KEYS, "forecast_origin"], dtype={"대여소_ID": "string"})
    except (OSError, ValueError):
        return prediction.iloc[:0]
    updated = audit.loc[audit["forecast_origin"].eq("updated"), KEYS].drop_duplicates()
    return prediction.merge(updated, on=KEYS, validate="one_to_one")


def read_day_records(day, cutoff, publication, reference_hour):
    """Recover earlier demand and simulated reference hours from same-day run artifacts."""
    token = f"demand_forecast_{day:%Y%m%d}.csv"
    path = publication.forecast_path if publication else demand_predictor.WEATHER_PREDICTION_DIR / token
    archives = previous_generations(publication, day, cutoff)
    # The active forecast already carries the actual published vintages from earlier hours.
    records = read_forecast_record(path, day, cutoff)
    historical = pd.DataFrame(columns=["기준_날짜", *KEYS, *DEMAND])
    weather = pd.DataFrame()
    if not records.empty:
        records = records.sort_values("as_of", kind="stable")
        before = records.loc[records["기준_시간대"].lt(reference_hour)]
        historical = before.loc[~before.get("forecast_origin", pd.Series(index=before.index, dtype="object")).fillna("updated").eq("baseline")].drop_duplicates(KEYS, keep="last")[historical.columns]
        available = records["weather_issued_at"].le(records["weather_received_at"]) & records["weather_received_at"].le(records["as_of"])
        weather = records.loc[available].drop_duplicates("target_at", keep="last")
    else:
        return historical, weather, pd.DataFrame()
    states = []
    for generated, run_id, folder in archives:
        selected = before.loc[before["기준_시간대"].eq(generated.hour) & before["as_of"].eq(generated)]
        if folder.name.startswith("stock-"):
            selected = before.loc[before["기준_시간대"].eq(generated.hour)]
        if selected.empty:
            continue
        try:
            archived = Publication(folder, run_id, generated, generated, publication.database_target)
            reference = folder / "reference_rows.csv.gz"
            if reference.exists():
                saved = pd.read_csv(reference)
                observed = pd.to_datetime(saved["observed_at"], utc=True, errors="coerce")
                valid = (pd.to_datetime(saved["as_of"], utc=True, errors="coerce").eq(generated)
                         & observed.le(generated) & observed.ge(pd.Timestamp(generated).floor("h"))
                         & saved["기준_시간대"].eq(generated.hour))
                states.append(saved.loc[valid].merge(selected[KEYS], on=KEYS, validate="one_to_one"))
                continue
            window, _ = read_published_inputs(archived)
            stock = window["stock"].loc[window["stock"]["observed_at"].le(generated)]
            prediction = load_prediction_data(archived.forecast_path)
            absent = pd.DataFrame({"정류소_ID": [], "현재재고": [], "기준시각": pd.Series(dtype="datetime64[ns]")})
            latest, observed_at, opening, history = day_inventory(stock, day, absent, window["stock_history"])
            if pd.isna(observed_at) or observed_at.floor("h") != pd.Timestamp(generated).floor("h"):
                continue
            projected, _, _ = forecast_operating_day(prediction, latest, observed_at, opening, history, pd.DataFrame(), day)
            states.append(projected.merge(selected[KEYS], on=KEYS, validate="one_to_one"))
        except (OSError, ValueError, KeyError):
            continue
    past = pd.concat(states).drop_duplicates(KEYS, keep="last") if states else pd.DataFrame()
    return historical, weather, past


def day_bounds(analysis):
    """Extend the existing IFI evidence to every displayed hour without extending the forecast."""
    if analysis.inventory_history is None or analysis.projection.empty:
        return analysis.projection.reindex(columns=KEYS + BOUNDS + BOUND_EVIDENCE)
    opening = forecast_inventory(analysis.prediction, analysis.opening_stock, analysis.day)
    basis = live_bounds_basis(analysis.projection, opening)
    extended = bounds_from_history(basis, analysis.inventory_history, analysis.day, report_hours=range(24))
    actual = analysis.projection.reindex(columns=KEYS + BOUNDS + BOUND_EVIDENCE)
    return actual.set_index(KEYS).combine_first(extended.set_index(KEYS)).reset_index()


def day_stock(analysis):
    """Return known observations, with their original timestamps, for this operating day."""
    history = getattr(analysis, "inventory_history", None)
    if history is None:
        stock = analysis.stock_history
        if stock is None:
            stock = analysis.latest_stock.assign(observed_at=analysis.observed_at)
        history = stock.rename(columns={"station_id": "정류소_ID", "bike_count": "현재재고"}).assign(
            기준시각=pd.to_datetime(stock["observed_at"], utc=True).dt.tz_convert(KST).dt.tz_localize(None)
        )
    cutoff = analysis.observed_at if pd.notna(analysis.observed_at) else analysis.prepared_at
    local_cutoff = pd.Timestamp(cutoff).tz_convert(KST).tz_localize(None)
    return history.loc[history["기준시각"].dt.normalize().eq(analysis.day)
                       & history["기준시각"].le(local_cutoff) & history["현재재고"].notna()]


def observed_station_status(stock, bounds):
    """Classify observed bikes only where both bounds are available."""
    valid = stock.merge(bounds, on=KEYS, how="inner", validate="one_to_one").dropna(
        subset=["현재재고", "하한재고", "상한재고"]
    )
    valid["운영상태"] = "적정"
    valid.loc[valid["현재재고"].lt(valid["하한재고"]), "운영상태"] = "공급부족"
    valid.loc[valid["현재재고"].gt(valid["상한재고"]), "운영상태"] = "공급과잉"
    return valid
