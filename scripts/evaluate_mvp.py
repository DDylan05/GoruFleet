"""Read-only, paired retrospective evaluation. Run from the project root."""
from pathlib import Path
import hashlib
import sqlite3
import numpy as np
import pandas as pd

from utils.live_inventory import (BOUNDS, KEYS, bounds_from_history, classify_projection,
                                  forecast_inventory, simulate_live_response)
from utils.operations_simulator import load_prediction_data
from utils.relocation_planner import build_vehicle_visit_plan, haversine_distance, load_station_master

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "mvp_evaluation"
DAY = pd.Timestamp("2026-12-21")
LABELS = ["공급부족", "적정", "공급과잉"]
METHODS = ["00시 기준", "최신 관측"]
HOUR = pd.Timedelta(hours=1)


def save(name, frame):
    OUT.mkdir(exist_ok=True)
    frame.to_csv(OUT / (name + ".csv"), index=False, encoding="utf-8-sig")


def plan_metrics(result, actual):
    plan = result["relocation"]
    visits = build_vehicle_visit_plan(plan)
    distance = 0.
    for _, route in visits.groupby("차량번호"):
        coordinates = list(route[["위도", "경도"]].itertuples(index=False, name=None))
        distance += sum(haversine_distance(*a, *b) for a, b in zip(coordinates, coordinates[1:]))
    stock = actual.set_index("대여소_ID")["실측"].copy()
    bounds = actual.set_index("대여소_ID")[BOUNDS]
    # Apply feasible simulated promotions first. Never create stock at a source.
    for src, dst, qty in result["promotion"][["공급정류소", "수요정류소", "가상이동량"]].itertuples(index=False, name=None):
        moved = min(qty, stock[src])
        stock[src] -= moved
        stock[dst] += moved
    unsupported = affected = 0
    for src, dst, qty in plan[["공급정류소_ID", "수요정류소_ID", "이동수량"]].itertuples(index=False, name=None):
        justified = min(qty, max(0, stock[src] - bounds.at[src, "상한재고"]),
                        max(0, bounds.at[dst, "하한재고"] - stock[dst]))
        unsupported += qty - justified
        affected += int(justified < qty)
        moved = min(qty, stock[src])
        stock[src] -= moved
        stock[dst] += moved
    return {"공급 가능량": result["relocation_supply"]["공급가능량"].sum(),
            "공급 필요량": result["relocation_demand"]["필요수량"].sum(),
            "총 이동 예정량": plan["이동수량"].sum(), "매칭 후 잔여 부족량": result["after_relocation"],
            "작업 정류소 수": visits["정류소_ID"].nunique(),
            "차량1 작업 묶음": plan["차량번호"].eq(1).sum(), "차량2 작업 묶음": plan["차량번호"].eq(2).sum(),
            "예정 방문 간 직선거리 km": distance / 1000, "실측 기준 일부 또는 전량 불필요한 묶음": affected,
            "실측 기준 불필요 수량": unsupported,
            "실측에 모의 조치 후 잔여 부족량": (bounds["하한재고"] - stock).clip(lower=0).sum()}


def replay():
    base = ROOT / "outputs"
    source = base / "prediction_results/demand_forecast_20261221.csv"
    forecast = load_prediction_data(source)
    # Contemporaneous file timestamp recorded on the original machine. Pin content for copies.
    published = pd.Timestamp("2026-12-21 03:22:04.420913")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == "bc4271807bce49dc6d459e695bb360cd1b38b496d1c72cc1f3980c23d84c6feb"
    assert forecast["기준_날짜"].eq(DAY).all() and not forecast.duplicated(KEYS).any()
    for _, hours in forecast.groupby("대여소_ID")["기준_시간대"]:
        assert set(hours) == set(range(24))
    def history(token):
        path = base / f"inventory_history/{token}_gangseo_station_history.csv"
        data = pd.read_csv(path, parse_dates=["기준시각"]).dropna(subset=["현재재고"])
        assert not data.duplicated(["정류소_ID", "기준시각"]).any()
        return data
    prior = history("20261221").loc[lambda d: d["기준시각"].lt(DAY)]
    stock = history("20261222")
    def snapshot(at):
        return stock.loc[stock["기준시각"].eq(at), ["정류소_ID", "현재재고"]].rename(
            columns={"정류소_ID": "station_id", "현재재고": "bike_count"})
    opening = forecast_inventory(forecast, snapshot(DAY), DAY)
    bounds = bounds_from_history(opening, prior, DAY)
    opening = classify_projection(opening, bounds)
    stations = load_station_master()
    samples, plans = [], []
    for hour in range(24):
        origin = DAY + hour * HOUR
        if origin <= published:
            continue
        update = classify_projection(forecast_inventory(forecast, snapshot(origin), origin), bounds)
        for lead in (1, 2, 3):
            end = origin + lead * HOUR
            if end > DAY + 24 * HOUR:
                continue
            period = hour + lead - 1
            actual = snapshot(end).rename(columns={"station_id":"대여소_ID", "bike_count":"실측"})
            cohort = opening.loc[opening["기준_시간대"].eq(period), [*KEYS, *BOUNDS, "예상종료재고"]].rename(
                columns={"예상종료재고": METHODS[0]})
            inputs = cohort.merge(update[[*KEYS, "예상종료재고"]], on=KEYS, validate="one_to_one").rename(
                columns={"예상종료재고": METHODS[1]})
            cohort = inputs.merge(actual, on="대여소_ID", validate="one_to_one")
            samples.append(cohort.assign(기준시각=origin, 대상시각=end, 예측거리=lead))
            if lead != 1:
                continue
            eligible = cohort.dropna(subset=BOUNDS)
            ids = set(inputs.dropna(subset=BOUNDS)["대여소_ID"])
            assert ids <= set(eligible["대여소_ID"]), "계획의 공통 실측 평가에 필요한 정류소가 누락됐습니다."
            for name, projection in zip(METHODS, (opening, update)):
                current = projection.loc[projection["기준_시간대"].eq(hour) & projection["대여소_ID"].isin(ids)]
                result = simulate_live_response(current, stations, DAY, 3, hour, confirmed_station_ids=ids)
                plans.append({"기준시각": origin, "방식": name, **plan_metrics(result, eligible)})
    return pd.concat(samples, ignore_index=True), pd.DataFrame(plans)


def accuracy(samples):
    metrics, matrices = [], []
    for lead, subset in [("전체", samples), *list(samples.groupby("예측거리"))]:
        for method in METHODS:
            err = subset[method] - subset["실측"]
            valid = subset.dropna(subset=BOUNDS)
            def state(col):
                return np.select([valid[col] < valid["하한재고"], valid[col] > valid["상한재고"]],
                                 [LABELS[0], LABELS[2]], default=LABELS[1])
            cm = pd.crosstab(state("실측"), state(method)).reindex(index=LABELS, columns=LABELS, fill_value=0)
            record = {"예측거리":lead,"방식":method,"표본":len(err),"정류소":subset["대여소_ID"].nunique(),
                      "기준시간대":subset["기준시각"].nunique(),"대상시간대":subset["대상시각"].nunique(),
                      "MAE":err.abs().mean(),"RMSE":np.sqrt((err**2).mean()),"평균 편향":err.mean(),
                      "분류 표본":len(valid),"정확도":np.trace(cm)/len(valid),
                      "미탐 부족":cm.loc[LABELS[0]].sum()-cm.iloc[0,0],"적정을 부족으로 오탐":cm.iloc[1,0]}
            for label in LABELS:
                tp, predicted, measured = cm.at[label,label], cm[label].sum(), cm.loc[label].sum()
                for stat, num, denom in (("정밀도",tp,predicted),("재현율",tp,measured),("F1",2*tp,predicted+measured)):
                    record[label+" "+stat] = num/denom if denom else np.nan
                for predicted_label in LABELS:
                    matrices.append({"예측거리":lead,"방식":method,"실측":label,"예측":predicted_label,"표본":cm.at[label,predicted_label]})
            record["macro F1"] = np.mean([record[label+" F1"] for label in LABELS])
            metrics.append(record)
    return pd.DataFrame(metrics), pd.DataFrame(matrices)


def coverage():
    internal = pd.read_csv(ROOT/"outputs/experiments/gangseo_internal_20261104_20261217.csv")
    expanded = pd.read_csv(ROOT/"outputs/live_training/live_training_20260919_20261217.csv")
    keys = ["기준_날짜","기준_시간대","정류소_ID"]
    expanded = expanded.loc[expanded["기준_날짜"].between("2026-11-04","2026-12-17")]
    joined = internal.merge(expanded,on=keys,how="outer",indicator=True,validate="one_to_one")
    assert joined["_merge"].eq("both").all() and len(joined)==44*24*188 and not joined.isna().any().any()
    return [(col+" 이벤트",joined[col+"_x"].sum(),joined[col+"_y"].sum()) for col in ("대여","반납")]


def run():
    samples, plans = replay()
    metrics, matrix = accuracy(samples)
    save("station_pairs",samples)
    save("accuracy",metrics)
    save("confusion_matrix",matrix)
    save("relocation",plans)
    rows = []
    def row(metric,a,b,rate,note):
        rows.append(dict(zip(["평가 항목","기존 방식","개선 방식","개선율(%)","비교 조건 및 표본 수"],[metric,a,b,rate,note])))
    for lead, group in metrics.groupby("예측거리",sort=False):
        old,new = [group.set_index("방식").loc[m] for m in METHODS]
        for metric in old.index.drop(["예측거리","표본","정류소","기준시간대","대상시간대","분류 표본"]):
            a,b = old[metric],new[metric]
            rate = 100*(a-b)/a if metric in ["MAE","RMSE"] and a else None
            n = old["표본"] if metric in ["MAE","RMSE","평균 편향"] else old["분류 표본"]
            row(f"{lead} · {metric}",a,b,rate,f"12/21 사후 재현 · {int(n)}건")
    for metric in plans.columns.drop(["기준시각","방식"]):
        avg = plans.groupby("방식")[metric].mean()
        row(metric,avg[METHODS[0]],avg[METHODS[1]],None,"독립적인 1시간 계획 20쌍의 평균")
    totals = coverage()
    totals.append(("대여·반납 이벤트 합계",sum(v[1] for v in totals),sum(v[2] for v in totals)))
    for metric,a,b in totals:
        row(metric,a,b,100*(b-a)/a,"11/04~12/17 · 188개 × 1,056시간")
    row("백필 소요 초",57.32,20.64,100*(1-20.64/57.32),"제공된 4개 동일 시간대 실험 · 순차 → 3개 병렬")
    row("일일 예정 수집 기회",1,24,None,"설계 주기 24시간 → 1시간")
    row("백필 슬롯 완결률",None,100,None,"사용자 검증 2,184/2,184 · 예약 실행과 별개")
    checkpoint = ROOT / "outputs/experiments/gangseo_internal_20261104_20261217.slots.sqlite3"
    from contextlib import closing
    with closing(sqlite3.connect(checkpoint.as_uri()+"?mode=ro",uri=True)) as conn:
        slots = pd.read_sql_query("SELECT source_date, source_hour, status FROM slots",conn)
    expected = pd.date_range("2026-11-03","2026-12-18",inclusive="left",freq="h")
    succeeded = set(pd.to_datetime(slots.loc[slots.status.eq("success"),"source_date"])
                    + pd.to_timedelta(slots.loc[slots.status.eq("success"),"source_hour"],unit="h"))
    row("내부 이동 실험 슬롯 완결률", None, 100*len(set(expected)&succeeded)/len(expected),None,
        "로컬 SQLite 체크포인트 · 이월 반납 조회일 포함 1,080시간")
    row("재고 확인률",None,186/188*100,None,"제공된 페이지 전체 조회 검증 186/188")
    for metric in ("예약 실행 횟수","예약 정상 실행률","전체 성공·부분 성공·실패 비율","누락 슬롯 재수집 복구율","실제 차량 주행거리"):
        row(metric,None,None,None,"예약 트리거별 실행·시도 이력 또는 실제 차량 이동 기록 필요")
    report = pd.DataFrame(rows)
    save("comparison",report)
    return report
