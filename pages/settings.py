from datetime import datetime
import json

import pandas as pd
import streamlit as st
from utils.public_snapshot import public_mode

from utils.live_data_probe import KST
from utils.demand_predictor import BASE_DIR
from utils.live_refresh import read_refresh_status
from utils.live_views import format_time, get_live_store, live_ai_context, usage_slot_counts
from utils.operations_assistant import render_operations_assistant
from utils.page_header import render_page_title
from utils.promotion_settings_ui import render_promotion_settings
from utils.relocation_settings_ui import render_relocation_settings


# ==========================================
# 1. 페이지 제목
# ==========================================

render_page_title("시스템 설정")
now = datetime.now(KST)
view = get_live_store().get(now)
analysis = view.analysis
render_operations_assistant("settings", context=live_ai_context(analysis, view.message))

with st.expander("데이터 갱신 상세"):
    worker = {} if public_mode() else read_refresh_status()
    labels = {"published": "새 예측 발행 완료", "up_to_date": "최신 발행 유지", "predicting": "예측 실행 중",
              "waiting_for_collection": "수집 결과 대기", "waiting_for_current_stock": "최신 재고 대기",
              "waiting_for_matching_forecast": "재고와 연결되는 예측 대기", "failed": "예측 갱신 실패",
              "collection_journal_unavailable": "연결된 Neon 브랜치에서 자동 수집 기록을 확인할 수 없음"}
    if worker:
        st.caption(f"로컬 예측 작업 · {labels.get(worker.get('status'), '상태 미확인')} · {worker.get('checked_at', '')}")
        if worker.get("status") == "failed":
            st.warning(f"직전 갱신 오류 · {worker.get('error_type', '원인 미확인')}")
    elif not public_mode():
        st.caption("로컬 예측 작업의 최근 실행 기록이 없습니다.")
    if view.message:
        st.warning(view.message)
    st.caption(f"최근 조회 시도 {format_time(view.last_attempt)}")
    if public_mode():
        from utils.public_snapshot import manifest

        info = manifest()
        if info.get("collection_completed_at"):
            st.caption(f"수집 완료 · {format_time(pd.Timestamp(info['collection_completed_at']))} KST")
        mode = {"new": "기존 모델로 새 예측 완료", "reused": "저장된 예측 재사용"}.get(info.get("forecast_mode"), "방식 미확인")
        st.caption(f"공개 분석 · {mode} · {format_time(analysis.prepared_at)} KST")
    if analysis is not None:
        publication = getattr(analysis, "publication", None)
        st.dataframe(pd.DataFrame([
            ("운영 기준일", analysis.day.strftime("%Y-%m-%d")),
            ("재고 수집 시각", format_time(analysis.observed_at)),
            ("이용 실적 최종 저장", format_time(analysis.usage_at)),
            ("예측 파일 갱신", format_time(analysis.forecast_file_at)),
            ("예측 입력 마감", format_time(analysis.demand_cutoff)),
            ("예측 적용 방식", "저장 예측 재사용" if publication and publication.folder.name.startswith("stock-") else "발행 예측"),
            ("Neon 수집 실행 ID", str(publication.run_id) if publication else "미확인"),
            ("Neon 운영 대상 코드", publication.database_target or "미확인" if publication else "미확인"),
            ("분석 갱신", format_time(analysis.prepared_at)),
        ], columns=["항목", "시각 (KST)"]), hide_index=True)
        slot_counts = usage_slot_counts(analysis, now)
        if slot_counts is None:
            st.caption("기준일 원본 이용 이력 수집 범위 미확인")
        else:
            stored, missing, due = slot_counts
            st.caption(f"기준일 원본 이용 이력 저장 {stored}/24시간대 · 지연 확인 대상 {due}개 중 {missing}개 미수집")
        for note in analysis.notes:
            st.caption(note)

with st.expander("수요 예측 모델 성능"):
    directory = BASE_DIR / "models" / "weather_lags_candidate" / "rf-weather-lags-20261217"
    try:
        if public_mode():
            from utils.public_snapshot import manifest, table
            settings, metrics = manifest()["model"], table("metrics")
        else:
            settings = json.loads((directory / "training_settings.json").read_text(encoding="utf-8"))
            metrics = pd.read_csv(directory / "evaluation_metrics.csv", encoding="utf-8-sig")
        evaluation = settings["prior_evaluation"]
        st.caption(f"{settings['version']} · {settings['station_count']}개 정류소 · 최종 학습 "
                   f"{settings['final_training_start']}–{settings['final_training_end']} · "
                   f"검증 {evaluation['validation_start']}–{evaluation['validation_end']}")
        st.dataframe(metrics, hide_index=True)
        st.caption("과거 실측 기상 기반 비교 실험 결과입니다. 실제 예보를 사용한 운영 성능은 확인 중입니다.")
    except (OSError, ValueError, KeyError):
        st.info("후보 모델의 성능 기록을 읽을 수 없습니다.")

st.caption(
    "프로모션과 직접 재배치 시뮬레이션에 적용할 운영 정책과 제한 조건을 설정합니다."
)

st.divider()


# ==========================================
# 2. 프로모션 및 직접 재배치 운영 설정
# ==========================================

# 한 설정 영역에서 예상 못 한 오류가 나도 다른 영역과 나머지 페이지는 계속 표시한다.
try:
    render_promotion_settings()
except Exception as error:
    st.error(f"프로모션 운영 설정을 표시하지 못했습니다: {error}")

st.divider()

try:
    render_relocation_settings()
except Exception as error:
    st.error(f"직접 재배치 운영 설정을 표시하지 못했습니다: {error}")


# ==========================================
# 3. 데이터 캐시 초기화 (자주 쓰지 않는 관리 기능)
# ==========================================

st.divider()

with st.expander("데이터 새로고침"):
    st.caption(
        "화면에 이전 데이터가 남아 있는 것 같을 때만 사용하세요. 저장된 CSV 파일을 다시 읽도록 캐시를 초기화합니다."
    )

    if st.button("캐시 초기화", key="settings_clear_cache", disabled=public_mode()):
        st.cache_data.clear()
        st.success("캐시를 초기화했습니다. 다음 화면 실행 시 파일을 다시 읽습니다.")
