"""Public read-only view. All inputs come from the bundled publication."""
import json
from datetime import datetime
from pathlib import Path
import pandas as pd
import streamlit as st

st.set_page_config(page_title="GoruFleet 2.0",page_icon="🚲",layout="wide")
data = json.loads(Path(__file__).with_name("snapshot.json").read_text(encoding="utf8"))
stock = datetime.fromisoformat(data["stock_at"])
published = datetime.fromisoformat(data["published_at"])
st.title("GoruFleet 운영 대시보드")
st.caption(f"저장된 운영 분석 · 기준일 {data['day']} · 재고 관측 {stock:%H:%M} · 마지막 분석 {published:%Y-%m-%d %H:%M} KST")
stations = pd.DataFrame(data["stations"])
dashboard, detail, simulation = st.tabs(["운영 현황","정류소 상세","프로모션·직접 재배치"])
with dashboard:
    for card, label in zip(st.columns(4), ["관측 재고 합계","공급부족","적정","공급과잉"]):
        if label == "관측 재고 합계":
            value = stations["관측재고"].sum(min_count=1)
            card.metric(label,"미확인" if pd.isna(value) else f"{value:,.0f}대")
        else:
            counts = stations["운영상태"].dropna()
            card.metric(label, f"{counts.eq(label).sum()}개소" if len(counts) else "미확인")
    hourly = pd.DataFrame(data["hours"]).set_index("시간대")
    for area, what in zip(st.columns(2),("대여","반납")):
        area.subheader(f"시간대별 {what} 실적 및 예측")
        area.line_chart(hourly[[f"실제 {what}", f"{what}예측건수"]])
with detail:
    names = stations.set_index("대여소_ID")["대여소명"].fillna("")
    selected = st.selectbox("정류소",names.index,format_func=lambda value: f"{value} {names[value]}")
    st.dataframe(stations.loc[stations["대여소_ID"].eq(selected)],hide_index=True)
with simulation:
    st.subheader("기준 시간대의 운영 시뮬레이션")
    if data["scenarios"]:
        scenarios = {record["단계"]:record for record in data["scenarios"]}
        stage = st.radio("프로모션 단계",list(scenarios),horizontal=True)
        current = scenarios[stage]
        for card,key in zip(st.columns(3),("모의 프로모션 이동량","재배치 예정량","매칭 후 잔여 부족량")):
            card.metric(key,f"{current[key]}대")
        st.dataframe(pd.DataFrame(current["작업 계획"]),hide_index=True)
    else:
        st.info("이 분석 시점에는 저장할 수 있는 대응안이 없습니다.")
