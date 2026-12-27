"""Export selected aggregates from the local active publication for the read-only site."""
from pathlib import Path
import json

import pandas as pd

from utils.live_analysis import load_live_analysis
from utils.live_refresh import read_publication

DEST = Path(__file__).resolve().parents[1] / "public_demo" / "snapshot.json"


def records(frame):
    return json.loads(frame.to_json(orient="records", force_ascii=False, double_precision=4))


def main():
    pub = read_publication()
    if pub is None or pub.published_at is None:
        raise ValueError("발행 시각이 있는 로컬 분석이 필요합니다.")
    analysis = load_live_analysis(pub.cutoff, publication=pub)
    if analysis.issue:
        raise ValueError(analysis.issue)
    reference = pd.read_csv(pub.folder / "reference_rows.csv.gz")
    names = analysis.stations[["대여소_ID","대여소명"]]
    ids = analysis.prediction[["대여소_ID"]].drop_duplicates()
    stocks = analysis.latest_stock.rename(columns={"station_id":"대여소_ID","bike_count":"관측재고"})
    stations = (ids.merge(names, how="left",validate="one_to_one")
                .merge(stocks[["대여소_ID","관측재고"]],how="left",validate="one_to_one")
                .merge(reference[["대여소_ID","하한재고","상한재고","예상종료재고","운영상태"]],how="left",validate="one_to_one"))
    forecast = analysis.prediction.groupby("기준_시간대")[["대여예측건수","반납예측건수"]].sum(min_count=1)
    observed = analysis.events.loc[analysis.events.station_id.isin(ids["대여소_ID"])]
    usage = observed.groupby("hour")[["rent","return"]].sum(min_count=1).rename(columns={"rent":"실제 대여","return":"실제 반납"})
    hourly = pd.DataFrame(index=pd.Index(range(24),name="시간대")).join(usage).join(forecast)
    scenarios = []
    for stage, response in sorted(analysis.responses.items()):
        plan = response["relocation"]
        scenarios.append({"단계":stage,"모의 프로모션 이동량":int(response["promotion"]["가상이동량"].sum()),
                          "재배치 예정량":int(plan["이동수량"].sum()),"매칭 후 잔여 부족량":int(response["after_relocation"]),
                          "작업 계획":records(plan[["차량번호","차량작업순번","공급정류소_ID","수요정류소_ID","이동수량"]])})
    payload = {"day":str(analysis.day.date()),"stock_at":pub.stock_at.isoformat(),"published_at":pub.published_at.isoformat(),
               "stations":records(stations),"hours":records(hourly.reset_index()),"scenarios":scenarios}
    tmp = DEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload,ensure_ascii=False,allow_nan=False,separators=(",",":")),encoding="utf8")
    tmp.replace(DEST)


if __name__ == "__main__":
    main()
