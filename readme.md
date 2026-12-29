# GoruFleet 2.0 · 서울 강서구 따릉이 운영 의사결정 지원

강서구 운영 담당자가 관측 재고와 대여·반납 전망을 함께 보고, 공급 부족·과잉 정류소의 프로모션 및 차량 작업을 검토하는 Streamlit 서비스다. 1.0은 확보한 OD 파일과 00시 재고를 기준으로 하루를 시뮬레이션했다. 2.0은 서울시·기상청의 시간별 수집 결과를 연결하고 새 재고가 관측되면 그 시점부터 전망을 갱신한다. 재고 미확인 정류소는 대응 후보에서 제외한다.

### 공개 데모 실행

프로젝트 루트에서 다음 명령을 실행한다. 공개 화면은 운영 앱과 같은 일곱 페이지를 사용하며 저장된 운영일과 마지막 발행 시각(KST)을 표시한다. 공개 자료는 public_demo/analysis.zip에 담긴 조회용 집계·실측·예측 및 시뮬레이션 테이블이다. 지도는 외부 타일과 도로 API 없이 좌표와 방문 순서를 보여 준다. 차량 배정과 프로모션 적용은 방문자 세션에만 반영된다. 12월 21~27일 재고 및 22·27일 저장 실적을 이력 페이지에서 비교할 수 있다. AI 메뉴는 기존 보고서의 보관 화면을 제공한다.

기준일과 시간대 선택은 대시보드, 상세 현황, 프로모션 및 직접 재배치 페이지가 공유한다. 선택 가능한 전체 분석은 저장된 발행본 기준이며, 공개 묶음에는 2026-12-27 15시 발행본이 들어 있다. 운영 이력에서는 날짜와 시간을 별도로 비교한다. 공개 화면에서도 AI 도우미와 보고서의 탐색 화면을 열 수 있으며, 답변 전송과 보고서 생성 버튼은 비활성화된다.

```sh
python -m pip install -r public_demo/requirements.txt
python -m streamlit run public_demo/app.py
```

Streamlit Community Cloud에서는 저장소 `DDylan05/GoruFleet`, 브랜치 `codex/gorufleet-v2-live`, 진입점 `public_demo/app.py`를 선택한다. 공개 앱의 의존성은 같은 폴더의 requirements.txt에 있다. Secrets 입력은 필요 없다. 공개 앱은 GitHub `public-live-data` 브랜치에 검증 후 발행된 집계·예측 ZIP을 분당 한 번 확인한다. 새 발행본이 확인되면 열린 화면도 갱신한다. 조회 오류나 발행 지연 시 마지막으로 읽은 정상본을 유지하며, 첫 조회가 실패하면 배포에 포함된 자료로 표시한다. 비활성 앱은 절전 후 첫 접속에 기동 시간이 걸릴 수 있다. [Community Cloud 배포 문서](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/deploy)

운영 PC의 예약 작업은 프로젝트 루트에서 `python -m utils.live_refresh --saved-history-only --publish-public`을 주기적으로 실행한다. 새 수집분이 있을 때만 기존 모델로 분석하고, 로컬 정상 발행본이 바뀐 경우에만 검증된 ZIP을 데이터 전용 브랜치에 올린다. GitHub 쓰기 인증은 운영 PC에서만 사용한다. 운영 PC가 꺼져 있으면 새 예측과 공개 발행은 중단되며 Vercel 수집과 마지막 공개본 제공은 계속된다.

### 수집에서 운영 판단까지

1. Vercel Production이 매시 15분(KST)에 수집기를 실행한다. 서울시 대여·반납 이력 및 재고, 기상청 강서 AWS 실측 및 단기예보를 Neon PostgreSQL에 저장한다.
2. 수집기는 원본 조회 슬롯별로 집계를 교체하고 실행 상태와 단계별 결과를 기록한다. 중복 실행 잠금, 제한된 재시도, 누락 슬롯 보완과 지연 이력 재조회가 다음 주기의 복구를 지원한다. 부분 수집은 실행 기록에서 구분한다.
3. 로컬 예측 작업이 새 수집 결과를 감지해 기상·최근 이용량 RF를 추론한다. 최신 재고에서 첫 시간대의 남은 시간 비율만 반영해 재고 전망과 프로모션·재배치 시나리오를 계산한다. 입력 시점이 연결되지 않으면 마지막 정상 결과를 유지한다.
4. 운영자는 루트 앱에서 분석을 검토한다. 공개 데모용으로는 로컬 발행이 끝난 후 `python -m scripts.export_public_demo`를 실행해 선별한 관측·예측·모의 대응 결과를 내보낸다. 새 공개 스냅샷을 검토해 반영하면 웹에서도 같은 시각의 결과를 볼 수 있다.

### 운영 환경 실행

```sh
python -m pip install -r requirements.txt
python -m utils.live_operations check-db
python -m utils.live_refresh --watch
# 별도 터미널
python -m streamlit run app.py
```

운영 PC에는 학습 시와 호환되는 파이썬·scikit-learn 환경 및 비공개 모델 디렉터리가 필요하다. 후보 모델 경로는 `models/weather_lags_candidate/rf-weather-lags-20261217/`이다. 다음 날 기준 예측은 `python -m utils.daily_forecast`로 미리 저장할 수 있다. 로컬 PC가 꺼져도 Vercel 수집은 계속되며, 다음 분석 발행은 로컬 예측 프로세스 재개에 달려 있다.

운영 화면의 **최신 분석 갱신**은 과거 조회 선택을 해제하고 마지막 정상 발행본을 다시 읽는다. 새 수집분을 분석하려면 로컬 예측 작업이 발행을 완료해야 한다. 하루 이용량 그래프는 수집이 확인된 실적과 운영일 전에 저장한 일일 기준 예측, 분석 기준 시간 이후의 갱신 예측을 각각 표시한다. 저장 예측이 없는 시간은 공백으로 남는다.

| 설정 | 사용 위치 |
|---|---|
| `NEON_DATABASE_URL` | 수집기·로컬 예측·운영 Streamlit이 같은 운영 브랜치와 DB를 사용 |
| `SEOUL_OPENAPI_KEY`, `KMA_API_KEY` | 서울시 및 기상청 API 수집 |
| `KMA_FORECAST_RAINFALL_LABEL` | 확인한 강수 집계 구간에 따라 start 또는 end 지정 |
| `CRON_SECRET` | Vercel Production 예약 요청 인증 |
| 지도·경로 및 LLM 키 | 내부 운영 앱의 해당 기능에서만 사용 |

Vercel은 Production 환경 변수, 운영 PC는 프로세스 환경 변수 또는 로컬 `.streamlit/secrets.toml`을 사용한다. 인증값과 DB 백업은 저장소 밖에서 관리한다. 수집 전용 배포 패키지는 `python -m scripts.stage_vercel_collector <새_폴더>`로 준비한다. 이 명령은 로컬 폴더만 생성한다.

### 검증된 개선 효과

| 항목 | 결과 | 비교 조건 |
|---|---|---|
| 데이터 활용 범위 | 이벤트 880,304 → 958,876건, 8.93% 확대 | 44일·188개 정류소, 내부 이동만 집계한 경우와 비교 |
| 백필 처리 시간 | 57.32 → 20.64초, 64.0% 단축 | 같은 4개 슬롯, 순차 대비 3개 병렬 |
| 갱신 주기 | 일 단위 → 시간 단위 자동 수집 | 예약 설계 주기 |
| 대여·반납 예측 MAE | 각각 35.7%, 36.6% 감소 | 동일 검증 기간의 기존 RF 대비, 과거 실측 기상 사용 |
| 1시간 뒤 재고 MAE | 6.10 → 2.08대, 65.9% 감소 | 12월 21일 187개 정류소 × 20시간 사후 재현 |
| 운영 상태 정확도 | 66.77% → 81.25% | 같은 날 1~3시간 예측 10,659건 |
| 공급 부족 미탐 | 1,575 → 1,019건, 35.3% 감소 | 동일한 관측 재고·하한·상한으로 평가 |
| 실측 재고로 뒷받침되지 않는 재배치 추천량 | 계획당 32.25 → 17.20대, 46.7% 감소 | 같은 날 20쌍의 모의 계획 |

재고 및 재배치 수치는 **12월 21일 187개 정류소의 사후 재현·시뮬레이션** 결과다. 수요 예측과 운영 규칙을 고정해 최신 재고 반영 효과를 측정했다. 실제 차량 비용 절감 및 미래 예보를 사용한 수요 예측 성능은 추가 운영 기록으로 검증할 과제다. 향후에는 모델 용량·로딩 시간 절감과 발행 자동화를 우선한다. [검증 결과와 혼동행렬 산출 방법](docs/mvp_evaluation.md)

<details>
<summary>1.0 설계 배경과 2.0 개발·운영 세부 기록</summary>

지역·시간대별 재고 불균형을 분석하고, 이용자 참여형 프로모션과 직접 재배치 계획을 통해 **운영 담당자의 의사결정을 지원하는 솔루션입니다.**

[**웹 데모 바로가기**](https://gorufleet.streamlit.app/)

## 1. 프로젝트 개요

### 프로젝트 목적

PM 운영 과정에서 발생하는 지역·시간대별 재고 불균형 문제를 데이터 기반으로 분석하고, 운영 담당자의 재고 균형 의사결정을 지원하는 솔루션 **GoruFleet**을 구현했습니다.

수요 예측을 기반으로 거점별 운영 현황을 파악하고, 재고 과잉 거점에서 부족 거점으로 이용자의 이동을 유도하는 프로모션 시나리오를 설계합니다. 또한 프로모션 이후에도 남아 있는 재고 불균형을 해소할 수 있도록 직접 재배치 계획을 제공합니다.

![GoruFleet 운영 대시보드](assets/dashboard_overview1.png)

### 기획 대상 사용자

**민간 PM 운영사의 운영 담당자**

- 거점별·시간대별 수요 및 재고 현황 파악
- 수요 변화에 따른 운영 대응 우선순위 판단
- 프로모션 운영 여부 및 보상 조건 결정
- 프로모션 이후 잔여 재고 불균형에 대한 재배치 계획 수립

### 프로젝트 범위 및 데이터 활용

본 프로젝트는 서울시 공공자전거 따릉이의 공개 데이터를 활용하여 민간 PM 운영 환경을 가정하고 제작한 개인 포트폴리오 프로젝트입니다.

실제 민간 PM 운영사의 내부 데이터를 확보하기 어려운 점을 고려해 공개 대여 이력을 대체 데이터로 활용했으며, 이를 바탕으로 수요 예측, 재고 분석, 프로모션 시뮬레이션 및 재배치 계획 수립 기능을 구현했습니다.

*실제 운영사에 납품하거나 현장에 적용한 서비스는 아니며, 공개 데이터를 기반으로 운영 문제를 정의하고 의사결정 지원 로직을 구현하는 데 목적을 두었습니다.*


## 2. 문제 정의 및 기획 배경

### 공유 PM 시장과 운영 환경

국내 공유형 PM 시장은 초기 성장 이후 기업 간 경쟁 심화와 규제 환경 변화 등을 겪으며 시장이 재편됐습니다. 삼정KPMG의 2025년 시장 분석에 따르면 국내 공유형 마이크로 모빌리티 기업의 주요 과제로 수익성 악화와 운영 효율성 저하를 지적하고 있습니다.

이러한 환경에서 운영사는 신규 이용자 확보뿐 아니라 기기 운영에 필요한 비용을 관리하고, 한정된 운영 자원을 효율적으로 활용하는 것이 중요해지고 있습니다.

### 운영사의 핵심 문제: 지역·시간대별 재고 불균형

PM 이용 수요는 지역의 특성과 시간대에 따라 달라집니다. 예를 들어 출근 시간에는 주거 지역에서 업무·산업 지역이나 대중교통 거점으로 이동 수요가 집중되는 반면, 주간에는 상업·업무 시설이나 생활 편의시설 주변으로 수요가 옮겨갈 수 있습니다. 이처럼 시간대별 이동 방향과 수요 발생 지역이 바뀌면 일부 정류소에서는 재고 부족이, 다른 정류소에서는 재고 과잉이 발생할 수 있습니다.

이러한 불균형이 반복되면 이용자가 원하는 위치에서 기기를 이용하기 어려워지고, 운영사는 수요가 발생하는 지역에 적절한 공급량을 유지하기 위한 추가적인 관리 업무를 수행해야 합니다.

### 기존 대응 방식의 부담

운영사는 재고가 부족한 지역에 기기를 공급하기 위해 현장 인력과 운송 차량을 투입하여 직접 수거·재배치하는 방식으로 대응할 수 있습니다.

그러나 수요와 재고 상태는 지역과 시간대에 따라 계속 변하기 때문에 직접 재배치만으로 대응할 경우 인력, 운송 비용 및 작업 시간이 반복적으로 발생합니다. 또한 기기 수거와 이동, 주차 관리 과정에서 현장 운영 부담과 주민 불편이 발생할 가능성도 있습니다.

따라서 운영 인력의 직접 재배치에만 의존하기보다, 이용자의 자발적인 이동을 활용해 재고 불균형을 일부 완화하는 대안이 필요하다고 판단했습니다.

### 해결 방향: 이용자 참여형 재배치

GoruFleet은 직접 재배치에 집중되던 운영 부담을 줄이기 위한 대안으로 **이용자 참여형 프로모션과 직접 재배치를 결합한 운영 방식**을 기획했습니다.

먼저 시간대별 수요 예측과 재고 분석을 통해 공급이 과잉된 거점과 부족한 거점을 파악합니다. 이후 이용자가 공급 과잉 거점에서 수요 부족 거점으로 기기를 이동하도록 유도하고, 이동에 대한 보상으로 마일리지를 제공하는 프로모션 시나리오를 설계합니다.

프로모션으로 해소되지 않은 재고 불균형은 현장 인력을 통한 직접 재배치 계획으로 보완합니다. 이를 통해 이용자 참여로 대응할 수 있는 물량과 운영 인력이 직접 처리해야 하는 물량을 구분하고, 운영 담당자가 상황에 맞는 대응 방식을 선택할 수 있도록 지원합니다.

마일리지 보상은 이용자의 이동 참여를 유도하는 수단인 동시에, 장기적으로는 서비스 재이용이나 기업의 다른 서비스로 고객을 유입할 수 있는 사업적 가능성도 고려했습니다.

> **참고:** 고객 유입 및 장기 이용 효과는 본 MVP에서 검증한 성과가 아니라 향후 검증이 필요한 기대효과입니다.


## 3. 솔루션 구조 및 운영 프로세스

GoruFleet은 수요 예측과 재고 분석을 바탕으로 운영 현황을 파악하고, 이용자 참여형 프로모션과 직접 재배치 계획을 통해 재고 불균형에 대응하도록 설계했습니다.

### 운영 프로세스

```mermaid

flowchart TB

    subgraph MONITOR["운영 현황 파악"]

        direction LR

        DASH["운영 대시보드"]

        STATION["정류소별 운영 분석"]

        DASH --> STATION

    end

    POLICY["운영 정책 설정"]

    subgraph PLAN["운영 대응 계획 수립"]

        direction TB

        PROMO["프로모션 시뮬레이션"]

        RELOC["직접 재배치 계획"]

        PROMO --> RELOC

    end

    AI_REPORT["AI 운영 보고서"]

    REVIEW["운영 대응안 검토"]

    STATION --> POLICY

    POLICY --> PROMO

    RELOC --> AI_REPORT

    AI_REPORT --> REVIEW

    REVIEW -.->|필요 시 정책 조정| POLICY

```

### 화면별 의사결정 지원 기능

| 화면 | 운영 담당자의 핵심 질문 | 주요 기능 및 산출물 |
|---|---|---|
| 운영 대시보드 | 현재 전체 운영 상태는 어떠한가? | 주요 운영 KPI, 실제·예측 이용량 비교, 정류소별 운영 상태 및 지도 |
| 정류소별 운영 분석 | 어느 정류소에서 언제 재고 부족·과잉이 발생하는가? | 정류소별·시간대별 재고 현황, 적정 재고 범위, 부족·과잉 수량 및 우선순위 |
| 프로모션 시뮬레이션 | 이용자 참여를 통해 어느 정도의 재고 불균형을 대응할 수 있는가? | 참여율 및 보상 조건별 예상 이동량, 마일리지 비용, 프로모션 적용 후 재고 변화 |
| 직접 재배치 계획 | 프로모션 이후 남은 불균형을 어떻게 처리할 것인가? | 공급·수요 정류소 매칭, 작업 묶음 생성, 차량별 작업 배정, 방문 순서 및 추천 경로, 작업지시서 |
| AI 운영 보고서 | 분석 결과를 어떻게 해석하고 공유할 것인가? | 운영 현황 및 주요 위험 요약, 분석 결과 기반 AI 보고서, Word 문서 출력 |
| 운영 정책 설정 | 어떤 운영 조건을 적용할 것인가? | 프로모션 참여율·마일리지 보상 조건, 재배치 거리·최소 이동 수량·최대 작업 묶음 수 설정 |

각 화면은 메뉴에서 독립적으로 접근할 수 있는 의사결정 도구이며, 위 다이어그램은 일반적인 활용 흐름과 기능 간 데이터 관계를 나타냅니다. 단, 직접 재배치 계획은 선택한 프로모션 단계의 결과를 입력 데이터로 사용합니다.

### 주요 화면
정류소별 운영 분석
![정류소별 운영 분석](assets/station_analysis.png)

프로모션 시뮬레이션
![프로모션 시뮬레이션](assets/promotion2.png)

재배치 계획
![직접 재배치 계획](assets/relocation.png)

AI 운영 도우미
![AI 운영 도우미](assets/ai_helper.png)

AI 운영 보고서
![AI 운영 보고서](assets/ai_report.png)

## 4. 주요 기획 및 문제 해결 사례

프로젝트 초기에는 이용 패턴과 정류소 간 연결 관계를 분석하는 방식으로 운영 문제를 해결하고자 했습니다. 그러나 실제 데이터를 분석하고 기능을 구현하는 과정에서 초기 접근 방식만으로는 정류소별 재고 불균형을 정량적으로 판단하기 어렵다는 점을 확인했습니다.

이에 따라 데이터의 특성과 실제 운영 과정에서 필요한 의사결정 기준을 고려해 분석 방식과 운영 로직을 단계적으로 개선했습니다.

### 4-1. 분석 방향 전환: 네트워크 분석에서 수요량 예측으로

**문제 및 대응**

초기에는 네트워크 분석을 통해 정류소 간 연결 관계와 이용 패턴을 파악하고, 이를 바탕으로 정류소 유형을 구분하는 방식을 구상했습니다.

그러나 운영 담당자가 재고 불균형에 대응하려면 정류소의 유형보다 시간대별 예상 대여량과 반납량, 그리고 그에 따른 재고 부족·과잉 규모를 파악하는 것이 더 중요하다고 판단했습니다.

이에 정류소 간 관계 분석 대신 정류소별·시간대별 대여량과 반납량을 예측하는 방식으로 전환했습니다. 예측 모델은 최근 90일의 이용 데이터를 학습하고, 마지막 14일을 별도 검증 기간으로 설정했습니다. 초기 검토했던 날씨 변수는 검증 과정에서 예측 성능 개선 효과가 제한적이어서 제외했습니다.

**구현 결과**

**대여량과 반납량을 각각 예측하는 Random Forest 모델을 구현했습니다.** 이를 통해 정류소 유형 분류 중심의 분석에서 벗어나, 시간대별 수요 변화와 재고 불균형을 정량적으로 파악할 수 있는 기반을 마련했습니다.

### 4-2. 재고 판단 기준 설계: 대여·반납량에서 실제 재고 기준으로

**문제 및 대응**

대여량과 반납량은 정류소에서 발생한 이동량이므로, 예측 결과만으로는 현재 재고가 충분한지 또는 어느 수준까지 확보해야 하는지 판단하기 어려웠습니다.

이를 보완하기 위해 서울시 공공자전거 API에서 예측 기준일 00시의 초기 재고를 수집하고, 직전 7일간의 시간대별 재고 이력을 추가로 활용하도록 설계했습니다. 이를 바탕으로 정류소별·시간대별 재고 분포를 분석해 적정 재고의 하한과 상한을 산출하도록 변경했습니다.

**구현 결과**

**초기 재고와 시간대별 대여·반납 예측량을 결합해 재고 변화를 시뮬레이션**하고, 정류소별 재고를 적정 범위와 비교해 공급 부족 및 과잉 상태를 판단할 수 있도록 구현했습니다.

### 4-3. 재배치 계획 개선: 이론적 최적화에서 운영 조건을 반영한 매칭으로

**문제 및 대응**

초기에는 공공자전거 재배치 관련 연구를 참고해 차량 이동 거리와 작업량을 고려하는 알고리즘을 구현하고자 했습니다. 하지만 연구 알고리즘을 현재 프로젝트의 데이터와 구현 범위에 그대로 적용하기 어려웠고, 초기 매칭 결과에서도 과도한 재배치 작업이 생성되는 문제가 있었습니다.

이에 공급 정류소와 수요 정류소의 조합을 생성한 뒤, 직선거리가 가까운 조합부터 순차적으로 매칭하는 탐욕적 방식으로 변경했습니다. 또한 최대 이동 거리, 최소 이동 수량, 최대 작업 묶음 수를 운영 설정으로 분리해 작업량을 제한하도록 설계했습니다.

**구현 결과**

매칭된 작업을 **2대의 차량에 배정하고, Kakao Mobility API를 활용해 차량별 도로 주행 추천 경로를 확인할 수 있도록 구현**했습니다. 또한 **차량별 방문 정류소를 운영자가 직접 편집**해 필요에 따라 방문 대상을 조정할 수 있도록 했습니다. 이를 통해 전체 경로의 최적성을 보장하기보다, 작업량과 이동 거리 등 운영 조건을 반영한 재배치 계획을 생성하도록 구성했습니다.

### 4-4. 프로모션 시뮬레이션 설계: 불확실한 참여율을 고려한 시나리오 구성

**문제 및 대응**

이용자의 자발적인 이동을 유도하는 프로모션을 구상했지만, 실제 운영 데이터가 없는 상황에서 참여율을 사전에 확정하기 어려웠습니다. 또한 참여율과 이동 거리에 따른 보상 수준에 따라 예상 이동량과 마일리지 지급 비용이 달라질 수 있었습니다.

이에 실제 참여율을 예측하는 대신 **3%, 5%, 10%를 가정 시나리오로 설정했습니다. 운영 담당자가 참여율 단계와 마일리지 보상 조건, 이동 거리에 따른 추가 보상 기준을 직접 조정할 수 있도록 설계**했습니다.

**구현 결과**

참여율과 보상 조건을 달리한 프로모션 시나리오를 비교하고, 조건별 예상 이동량과 마일리지 지급 비용을 확인할 수 있도록 구현했습니다. 또한 **참여 이동량을 반영한 재고 시뮬레이션을 통해 프로모션 적용 전후의 재고 불균형 변화를 확인할 수 있도록 구성**했습니다.

---

<details>
<summary><h2>5. 시스템 아키텍처 및 기술 구현</h2></summary>

### 5-1. 시스템 아키텍처

GoruFleet은 공공자전거 대여·반납 이력과 정류소 정보를 기반으로 수요를 예측하고, 별도의 재고 데이터를 결합해 운영 분석 결과를 생성합니다. 분석 결과는 프로모션 및 재배치 로직으로 전달되며, 최종 결과는 Streamlit 화면에서 확인할 수 있도록 구성했습니다.

```mermaid

flowchart TB

    subgraph INPUT["데이터 및 설정"]

        direction LR

        D1["대여·반납 이력<br/>대여소 마스터"]

        D2["재고 이력<br/>초기 재고 · 직전 7일 재고"]

        D3["운영 정책 JSON<br/>프로모션 · 재배치 설정"]

    end

    subgraph ANALYSIS["수요 및 재고 분석"]

        direction LR

        PRED["수요 예측"]

        FORECAST[("대여·반납 예측 결과")]

        STOCK["재고 분석<br/>예상 재고 · 적정 재고 범위"]

        OPS[("운영 분석 결과")]

        PRED --> FORECAST --> STOCK --> OPS

    end

    subgraph PLAN["운영 계획 수립"]

        direction TB

        PROMO["프로모션 시뮬레이션"]

        RELOC["직접 재배치"]

        PROMO --> RELOC

    end

    subgraph UI["사용자 인터페이스"]

        direction LR

        U1["운영 대시보드<br/>정류소별 분석"]

        U2["프로모션"]

        U3["직접 재배치"]

        U4["AI 운영 지원<br/>운영 보고서 · 운영 도우미"]

        U5["운영 정책 설정"]

    end

    D1 --> PRED

    D2 --> STOCK

    OPS --> PROMO

    D3 --> PROMO

    D3 --> RELOC

    OPS --> U1

    PROMO --> U2

    RELOC --> U3

    OPS --> U4

    RELOC --> U4

    U5 --> D3

```

### 5-2. 핵심 기술 스택

| 구분 | 기술 | 활용 목적 |
|---|---|---|
| 개발 언어 | Python | 데이터 처리, 예측 모델 및 운영 로직 구현 |
| 애플리케이션 | Streamlit | 멀티페이지 대시보드 및 사용자 인터페이스 구성 |
| 데이터 처리 | Pandas, NumPy | 데이터 정제, 시간대별 집계, 재고·프로모션 시뮬레이션 |
| 머신러닝 | Scikit-learn | Random Forest 기반 대여·반납량 예측 및 성능 평가 |
| 데이터 시각화 | Plotly | 이용량, 재고 변화 및 운영 지표 시각화 |
| API 통신 | Requests | 서울시 및 카카오모빌리티 API 요청 |
| 모델 저장 | Joblib | 학습된 예측 모델 저장 및 로드 |
| LLM 연동 | OpenAI Python SDK, NVIDIA API | 운영 분석 결과 기반 AI 보고서 및 질의응답 생성 |
| 문서 출력 | python-docx, openpyxl | AI 보고서 Word 파일 및 재배치 작업지시서 Excel 파일 생성 |

### 5-3. 외부 서비스 연동

| 서비스 | 활용 기능 |
|---|---|
| 서울시 공공자전거 OpenAPI | 예측 기준 시각의 초기 재고 및 과거 시간별 재고 이력 수집 |
| Kakao Mobility Directions API | 차량별 방문 순서를 기준으로 도로 주행 추천 경로 조회 |
| Kakao Maps JavaScript SDK | 대여소 위치, 공급·수요 정류소 및 재배치 경로 지도 시각화 |
| NVIDIA API | 운영 지표 및 분석 결과를 바탕으로 AI 보고서와 질의응답 생성 |

### 5-4. 핵심 모듈별 구현 방식

| 핵심 모듈 | 주요 파일 | 구현 내용 |
|---|---|---|
| 수요 예측 | `daily_model_pipeline.py`<br/>`demand_predictor.py` | 대여·반납 데이터를 정류소별·시간대별로 집계하고, 대여 예측 모델과 반납 예측 모델을 별도로 학습합니다. Random Forest와 범주형 변수 인코딩을 적용해 수요를 예측합니다. |
| 재고 시뮬레이션 및 운영 분석 | `operations_simulator.py`<br/>`rolling_operations.py` | 초기 재고와 시간대별 대여·반납 예측량을 결합해 재고 변화를 계산합니다. 최근 7일간의 시간별 재고 이력을 활용해 적정 재고 범위를 산출하고, 실제 이용 실적과 예측 결과를 비교합니다. |
| 프로모션 시뮬레이션 | `promotion_simulator.py`<br/>`promotion_settings_ui.py` | 공급 과잉·부족 정류소와 이동 거리 조건을 바탕으로 프로모션 대상 조합을 생성합니다. 참여율 가정과 마일리지 보상 조건을 적용해 기대 이동량, 모의 이동량 및 예상 비용을 비교합니다. |
| 직접 재배치 계획 | `relocation_planner.py`<br/>`relocation_settings.py`<br/>`route_api.py` | 프로모션 이후 잔여 공급·수요를 가까운 정류소 조합부터 순차적으로 매칭합니다. 최대 이동 거리, 최소 이동 수량, 최대 작업 묶음 수를 적용하고, 작업을 2대의 차량에 배정한 뒤 방문 순서에 따른 도로 경로를 조회합니다. |
| AI 운영 보고서 | `pages/ai_report.py` | Python에서 계산한 운영 지표와 분석 결과를 구조화해 NVIDIA API에 전달하고, 사전에 정의한 보고서 구성에 따라 자연어 분석 내용을 생성합니다. Word 문서 출력 기능을 제공합니다. |
| AI 운영 도우미 | `operations_assistant.py` | 현재 화면의 맥락과 프로젝트 정보를 반영해 운영 관련 질문에 답변하는 대화형 도우미를 구현합니다. |
| 사용자 인터페이스 | `pages/` 내 각 화면 모듈 | 운영 대시보드, 정류소별 운영 분석, 프로모션, 재배치, AI 보고서, 운영 정책 설정 화면을 구성하고 Plotly 차트와 지도 컴포넌트를 통해 결과를 제공합니다. |

### 5-5. 수요 예측 모델 검증 결과

대여량과 반납량은 각각 별도의 Random Forest 모델로 예측했습니다. 최근 90일의 데이터를 기준으로 마지막 14일을 시간 순서에 따라 분리해 검증했으며, MAE, RMSE, R²를 사용해 성능을 평가했습니다.

| 예측 대상 | MAE | RMSE | R² |
|---|---:|---:|---:|
| 대여량 예측 | 1.4404 | 2.4845 | 0.7525 |
| 반납량 예측 | 1.3662 | 2.3694 | 0.7842 |

**검증 조건**

- 학습 데이터 기간: 2026.08.01 ~ 2026.10.29
- 검증 기간: 2026.10.16 ~ 2026.10.29 (14일)
- 입력 변수: 정류소 ID, 시간대, 요일
- 평가 단위: 정류소·시간대별 대여 및 반납 건수

*2026년 10월 30일 실행 당시의 검증 결과이며, MAE와 RMSE는 정류소·시간대별 건수 기준입니다. 단일 검증 구간의 결과이므로 다른 지역이나 실제 민간 PM 운영 환경에서 동일한 성능을 보장하지는 않습니다.*

</details>

---

## GoruFleet 2.0 — 실시간 운영 데모

2.0은 Neon의 최근 이용 실적과 실제 재고 관측을 바탕으로 **운영 대시보드**를 구성합니다. 상단 KPI 아래에 정류소 현황 지도와 우선 확인 목록이 나란히 표시됩니다. 하단의 **시간대별 이용 실적·예측 및 기상 변화**에서 이용량과 기온은 같은 시간축으로, 강수량은 아래쪽 막대로 비교합니다. 분석은 최신 재고 관측이 속한 KST 시간대를 자동으로 선택합니다. 분석·실적·예측 파일별 갱신 시각과 원본 슬롯 저장 범위는 **시스템 설정 → 데이터 갱신 상세**에서 확인할 수 있습니다.

운영 상세 현황, 프로모션 시뮬레이션, 직접 재배치 계획도 같은 분석을 사용합니다. 공통 분석은 앱 프로세스에서 공유하며 화면이 열려 있는 동안 5분마다 다시 조회합니다. **최신 분석 갱신**을 누르면 바로 갱신합니다. 갱신이 실패하면 프로세스가 기억하는 마지막 정상 결과와 지연 메시지를 표시합니다. 페이지는 `outputs/prediction_results/weather_candidate/`에 저장된 후보 예측을 읽습니다. 예측 생성은 Jupyter 또는 기존 예측 파이프라인에서 실행합니다. 프로모션 단계 선택은 같은 세션의 직접 재배치에도 적용됩니다.

**운영 이력 분석**에서 최근 7일 실적과 재고 관측을 날짜별로 비교할 수 있습니다. 이 화면의 날짜는 실시간 분석 기준에 영향을 주지 않습니다. 1.0 사전 분석 코드는 보존하며 실시간 메뉴에서는 제외합니다.

### 운영 상세 현황과 재고 갱신

**최신 분석 갱신**은 공유 분석 캐시를 건너뛰고 Neon에 저장된 실적·재고와 로컬 예측 파일을 다시 읽습니다. 재고 수집 시각은 `public.stock_snapshots.observed_at`에서 읽고, 수집 작업이 새 스냅샷을 저장한 뒤 바뀝니다. [자동 수집 배포 및 실행 확인](#vercel-자동-수집)

현재 KST 시각에서 표시 중인 관측 시각을 뺀 값이 **90분을 초과**하면 재고 지연 경고를 표시합니다. Neon 조회나 분석에 실패하면 마지막 정상 분석과 갱신 실패 안내를 표시할 수 있습니다. 이 경우 DB에 새 스냅샷이 있어도 화면에는 정상 분석에 사용한 이전 관측 시각이 남을 수 있습니다.

이용량은 성공적으로 저장된 원본에서 실제 대여·반납이 발생한 시간대로 집계합니다. 기준일의 원본 시간대가 종료된 뒤 90분이 지나도록 저장 기록이 없으면 대시보드에 이용 실적 수집 지연을 표시합니다. 2026-12-21 저녁 확인 당시 당일 원본 슬롯은 Neon에 0개였으며, 그래프에 표시된 00시 반납 19건은 전날 22시와 23시 원본의 자정 이후 반납분이었습니다. 같은 날 18시 서울시 원본 조회는 별도로 성공했습니다. 집계가 없는 구간은 그래프에서 비워 둡니다.

| 항목 | 1.0 사전 운영 상세 | 2.0 실시간 운영 상세와 변경 이유 |
|---|---|---|
| 헤더·조회 조건 | 행정구·기준일·시간대를 직접 선택 | 대시보드와 같은 헤더에서 강서구 최신 관측 기준일과 시간대를 자동 표시. 과거 날짜 비교는 운영 이력 분석, 예정일 선택은 1.0 화면에서 제공 |
| 화면 구성 | 전체 운영 추이, 정류소별 운영 현황, 정류소별 상세 분석 | 같은 3개 탭과 KPI, 카카오 지도·표를 사용. 정류소명 또는 ID 검색, 상태 필터, 지도·표 선택으로 상세 조회 |
| 그래프 | 실제 대여·반납 막대와 예측선, 실적 기반 추정 재고와 예측 운영 상태, 재고 상·하한 밴드 | 이용량 비교 그래프와 재고 밴드 유지. 최신 실측 재고를 재고 그래프에 별도 점으로 표시하고 실제 수집분과 저장된 예측을 비교. 전체 시간대 상태는 적정 범위가 있는 전망만 표시하며 1.0의 OD 기반 과거 추정 상태는 사전 화면에서 조회 |
| 표·근거 | 기준 시간대 목록, 최근 2·3시간 이용량 차이, IFI·과거 관측일수·분포 기반 하한·상한 | 같은 조회 항목을 제공. 분포 계산에서 이미 산출한 근거를 표시하고, 원본 OD나 점검 후보 파일이 없는 경우 고장 의심 건수를 미확인으로 표시 |

로컬 정류소 마스터는 ID와 주소·좌표를 제공합니다. 상세 화면은 [서울시 따릉이 실시간 대여정보](https://data.seoul.go.kr/dataList/OA-15493/A/1/datasetView.do)의 `stationId`로 공식 명칭을 연결합니다. 2026-12-21 20:47 KST에 확인한 명칭은 `data/gangseo_station_names.csv`에 포함되어 있습니다. 명칭이 확인되지 않은 정류소는 ID만 표시합니다.

### 수집 및 저장 원칙

- `tbCycleRentData`는 조회한 원본 시간대(`source_date`, `source_hour`)와 실제 대여·반납 발생 시간(`event_date`, `event_hour`)을 함께 보존합니다.
- 정상 이용 기준은 이용시간 1분 이상·이용거리 100m 이상입니다. 강서구에서 확인된 출발과 도착을 각자 실제 발생 시각에 집계하므로 행정구 경계 통과와 한쪽 정류소 ID 누락을 포함할 수 있습니다.
- 동일한 원본 시간대를 다시 수집하면 해당 슬롯의 집계만 하나의 트랜잭션에서 교체합니다. API 오류 또는 빈 응답은 기존 성공 집계를 덮어쓰지 않습니다.
- 현재 재고 `bikeList`는 모든 페이지를 읽은 뒤 저장합니다. 스냅샷에 있는 `0대`와 스냅샷에서 누락된 `미확인` 정류소를 다르게 표시합니다.
- 이후 전망은 최신 관측 재고에서 시작하며, 이전 실적의 순유입량을 다시 더하지 않습니다.

### Jupyter에서 최신 재고 전망과 운영 대응안 검증

화면은 최근 7일 중 재고 스냅샷이 있는 최신 날짜를 기준으로 기존 정책의 대응안을 갱신합니다. `최신 분석 갱신` 버튼으로 바로 확인할 수도 있습니다.

예를 들어 03:15 관측이면 03시 구간에는 대여·반납 예측의 75%를, 04시부터는 각 시간의 전체 예측을 적용합니다. 첫 구간의 시작 재고는 관측값이고 이후 구간의 시작 재고는 이전 구간의 예상 종료 가용 재고입니다. 예상 수급 적자는 `max(0, 예상 대여 - 시작 재고 - 예상 반납)`이며, 운영 정책의 하한 기준 부족량과 구분합니다. 대여를 먼저 처리하는 기존 시뮬레이션에서는 수급 적자가 0이어도 미충족 대여가 생길 수 있습니다.

아래 셀은 Neon을 읽기 전용으로 조회합니다. 당일 예측은 기존 `demand_forecast_YYYYMMDD.csv` 형식으로 읽습니다. 후보 모델 비교 시 `load_day_files(day, prediction_path=...)`에 별도 CSV를 전달하면 같은 재고·정책으로 검증할 수 있습니다.

```python
from datetime import timedelta

import pandas as pd
from utils.live_dashboard_data import day_inventory, load_day_files, read_dashboard_window
from utils.live_inventory import KEYS, available_response_hours, forecast_operating_day, simulate_live_response
from utils.live_operations import load_neon_database_url
from utils.relocation_planner import load_station_master

now = pd.Timestamp.now(tz="Asia/Seoul")
today = now.date()
window_start = today - timedelta(days=6)
live = read_dashboard_window(load_neon_database_url(), window_start, today)
stock = live["stock"].loc[live["stock"]["observed_at"].le(now)]
recent = stock.loc[stock["observed_at"].dt.date.ge(window_start)]
if recent.empty:
    raise ValueError("최근 7일에 재고 스냅샷이 없습니다.")
day = pd.Timestamp(recent["observed_at"].max().date())

prediction, bounds, file_history, warnings = load_day_files(day)
for warning in warnings:
    print(warning)
if prediction.empty:
    raise ValueError(f"{day:%Y-%m-%d} 수요 예측이 없습니다.")
latest, observed_at, midnight, history = day_inventory(stock, day, file_history)
projection, _, bounds_basis = forecast_operating_day(
    prediction, latest, observed_at, midnight, history, bounds, day,
)
confirmed = set(latest["station_id"])
roster = set(pd.read_csv("outputs/station_ids_v2.csv", dtype="string")["station_id"].str.strip())
print("관측 시각", observed_at, "재고 범위 기준", bounds_basis)
print("학습 대상", len(roster), "재고 확인", len(roster & confirmed), "미확인", sorted(roster - confirmed))
print("학습 대상 재고 합계", latest.loc[latest["station_id"].isin(roster), "bike_count"].sum())
print("전망 행 수", len(projection), "중복", projection.duplicated(KEYS).sum())
assert set(projection["대여소_ID"]) <= confirmed
assert not projection.duplicated(KEYS).any()
audit = [*KEYS, "시작재고_구분", "수요반영비율", "예상종료재고", "예상수급적자", "예상_미충족대여수요"]
assert not projection[audit].isna().any().any()
display(projection[audit].head(12))

stations = load_station_master()
hours = available_response_hours(projection, stations, confirmed)
if hours:
    result = simulate_live_response(projection, stations, day, 3, hours[0], confirmed_station_ids=confirmed)
    print("조치 전/프로모션 후/재배치 후 하한 기준 부족량",
          result["baseline_shortage"], result["after_promotion"], result["after_relocation"])
    display(result["promotion"], result["relocation"])
else:
    print("재고·예측·적정 범위를 모두 확보한 대응 시간대가 없습니다.")
```

### 환경 변수와 최초 실행

`SEOUL_OPENAPI_KEY`와 `NEON_DATABASE_URL`을 환경 변수 또는 `.streamlit/secrets.toml`에 설정합니다. Vercel Production은 환경 변수 `NEON_DATABASE_URL`, 로컬 예측과 Streamlit은 같은 Neon 브랜치와 DB를 가리키는 `NEON_DATABASE_URL`을 사용합니다. 로컬에서는 같은 이름의 환경 변수가 비밀 파일보다 우선합니다. `DATABASE_URL`과 `Neon_key`는 표준 키가 비어 있을 때 사용하는 호환 별칭입니다. 비밀 값은 저장소·노트북·로그에 넣지 않습니다.

`.streamlit/secrets.toml`에서 `Neon_key`는 Neon 연결 문자열, `weather_api_key`는 기상청 인증키로 읽습니다. 카카오 지도는 `KAKAO_MAP_JAVASCRIPT_KEY`를 사용하고 도로 경로 조회에는 `KAKAO_MOBILITY_REST_API_KEY`를 사용합니다. Neon 연결 전에는 카카오 지도에 정류소 위치를 표시합니다. Neon에 최근 기상 실측이 없으면 대시보드가 강서 AWS를 읽기 전용으로 조회합니다.

카카오 디벨로퍼스의 **앱 → 플랫폼 키 → JavaScript 키 → JavaScript SDK 도메인**에 Streamlit 주소를 등록하세요. 개발용 주소는 포트까지 포함합니다. 예를 들어 브라우저가 `http://localhost:8502/`에서 열려 있으면 `http://localhost:8502`를 등록합니다.

```powershell
python -m pip install -r requirements.txt
python -m utils.live_operations init-db
python -m utils.live_operations collect-day --date 2026-12-17
python -m utils.live_operations collect-stock
streamlit run app.py
```

한 시간만 재수집할 때는 다음을 사용합니다.

```powershell
python -m utils.live_operations collect-hour --date 2026-12-17 --hour 23
```

### 90일 학습용 수집과 집계

아래 명령은 학습 종료일을 포함한 최대 90일과, 학습 시작일 이전 대여의 늦은 반납을 포착하기 위한 추가 1일을 수집합니다. 이미 `success` 또는 확인된 `empty` 상태인 원본 시간대는 건너뛰고, 실패·미수집 시간대만 재시도하므로 중단 뒤 같은 명령을 다시 실행해도 중복 집계하지 않습니다.

```powershell
python -m utils.live_operations backfill-training-window --end-date 2026-12-17 --days 90 --return-lookback-days 1 --max-workers 3
python -m utils.live_training_data build --end-date 2026-12-17 --days 90 --return-lookback-days 1
```

백필은 기본 3개 시간대를 병렬로 처리합니다. `--max-workers`로 조절하며 `1`을 지정하면 순차 처리합니다. 일시적인 API 오류는 시간대별로 최대 두 번 재시도하고, HTTP 429의 `Retry-After` 대기 시간을 워커 간에 공유합니다. 진행률, 성공·실패, 분당 처리 슬롯 수와 예상 잔여 시간을 출력합니다.

Jupyter에서 재개할 때는 기존 수집 셀을 중단하고 아래 셀을 실행합니다. 이미 모듈을 불러온 커널에서는 재로드한 뒤 실행합니다. `source_start`와 `end_date`를 기존 수집 범위에 맞춥니다. 예시는 학습 대상 90일과 선행 원본 1일입니다.

```python
from datetime import date, timedelta
from importlib import reload

from utils import live_data_probe, live_operations

reload(live_data_probe)
reload(live_operations)
end_date = date(2026, 12, 17)
source_start = end_date - timedelta(days=90)
report = live_operations.collect_and_save_range(
    source_start, end_date,
    live_operations.load_seoul_api_key(),
    live_operations.load_neon_database_url(),
    live_data_probe.load_gangseo_ids(),
    max_workers=3,
)
display(report)
```

학습 CSV는 `outputs/live_training/`에 저장하며, 컬럼은 `기준_날짜`, `기준_시간대`, `정류소_ID`, `대여`, `반납`입니다. 대여·반납은 모두 실제 발생 시각으로 집계합니다. 대상일의 24개 원본 시간대와 반환 조회용 선행 원본 일수가 모두 완결되지 않았거나, 정류소 운영 증거(수집 이벤트 또는 재고 스냅샷)가 없으면 기본적으로 CSV 생성을 중단합니다. `--allow-partial`은 완결된 날짜와 운영 확인 정류소만 별도로 내보낼 때에만 사용합니다.

### 90일 수집 후 정류소 ID 비교와 학습 데이터 생성

2026-11-07의 1.0 예측 CSV와 `outputs/station_ids_v2.csv`의 정류소 ID가 188개 모두 일치했습니다. 1.0에만 있는 ID와 2.0에만 있는 ID는 각각 0개입니다. 강서구 마스터 224개 중 나머지 36개는 2.0 이용 기록에서 확인되지 않았습니다. 아래 셀은 Neon에서 2026-09-19~12-17 실제 발생 이벤트를 다시 확인합니다. 자정을 넘긴 반납을 포함하기 위해 원본 조회 범위는 09-18부터 사용합니다.

```python
from datetime import date
from importlib import reload
from pathlib import Path

import pandas as pd

from utils import live_training_data
from utils.live_data_probe import load_gangseo_ids
from utils.live_operations import load_neon_database_url
from utils.operations_simulator import load_prediction_data

reload(live_training_data)
from utils.live_training_data import (
    build_training_frame,
    compare_training_stations,
    eligible_training_dates,
    read_training_inputs,
)

start, end = date(2026, 9, 19), date(2026, 12, 17)
legacy = set(load_prediction_data(
    "outputs/prediction_results/demand_forecast_20261107.csv"
)["대여소_ID"])
master = load_gangseo_ids()
slots, events, _ = read_training_inputs(
    load_neon_database_url(), start, end, 1, include_stock_evidence=False
)
audit = compare_training_stations(events, legacy, master)
display(audit.groupby(["1.0 포함", "2.0 이용 확인"]).size().rename("정류소 수"))
display(audit.loc[
    audit["1.0 포함"].ne(audit["2.0 이용 확인"])
    | (audit["강서구 마스터"] & ~audit["2.0 이용 확인"])
])
included, incomplete = eligible_training_dates(slots, start, end, return_lookback_days=1)
print("완결 학습일", len(included), "미완결 학습일", incomplete)
print("학습 후보 정류소", int(audit["2.0 학습 후보"].sum()))
```

비교 결과를 확인한 뒤 다음 셀에서 학습 표를 만듭니다. 강서구 마스터에 있고 대상 기간에 대여·반납 중 하나라도 확인된 정류소를 포함합니다. 이용 미관측 정류소는 별도로 확인할 수 있도록 비교 표에 남깁니다. 해당 정류소의 90일을 모두 0건으로 채우려면 기간 내 운영을 확인할 별도 기록이 필요합니다.

```python
assert not incomplete and len(included) == 90
assert not (audit["2.0 이용 확인"] & ~audit["강서구 마스터"]).any()
selected_ids = set(audit.loc[audit["2.0 학습 후보"], "정류소_ID"])
verified_csv = Path("outputs/station_ids_v2.csv")
assert selected_ids == set(pd.read_csv(verified_csv, dtype="string")["station_id"].str.strip()), (
    "Neon의 학습 후보가 비교를 마친 2.0 정류소 목록과 다릅니다."
)
training_data, report = build_training_frame(
    events, slots, selected_ids, start, end,
    return_lookback_days=1, operating_station_ids=selected_ids,
)
display(report)
display(training_data.head())
```

188개가 포함되면 학습 표는 406,080행입니다. `report`에서 대여·반납 합계를 확인할 수 있습니다. 이 단계에서 생성한 `training_data`와 `report`는 아래 모델 갱신 함수에 바로 넘길 수 있습니다. CSV가 필요한 경우 다음 셀을 실행합니다.

```python
output = Path("outputs/live_training/live_training_20260919_20261217.csv")
output.parent.mkdir(parents=True, exist_ok=True)
training_data.to_csv(output, index=False, encoding="utf-8-sig", mode="x")
```

### 강서구 내부 이동 비교 실험

2026-11-04~12-17의 44일을 대상으로, 대여·반납 정류소 ID가 모두 강서구 마스터에 있는 기록을 원본 API에서 골라 집계합니다. 정상 이용 기준인 이용시간 1분 이상·거리 100m 이상을 유지하며, 실제 발생 시각 기준으로 검증된 188개 정류소의 대여·반납을 집계합니다. 첫날 반납을 위해 11-03 원본도 조회합니다.

프로젝트 루트의 Jupyter에서 아래 셀을 실행합니다. 서울시 API 키만 필요합니다.

```python
from importlib import reload
from utils import live_operations

reload(live_operations)
from utils.gangseo_internal_experiment import collect_internal_training_csv

result = collect_internal_training_csv(live_operations.load_seoul_api_key(), max_workers=3)
display(result)
```

완료 시 `outputs/experiments/gangseo_internal_20261104_20261217.csv`에 198,528행(188개 × 44일 × 24시간)을 저장합니다. 같은 폴더의 `.slots.sqlite3`는 실험 진행 상태와 집계만 보관합니다. 실패한 시간대가 있으면 같은 셀을 다시 실행해 로컬 체크포인트에서 이어서 진행합니다. 전체 원본 시간대 검증 후에만 CSV를 생성합니다.

데이터 범위의 효과를 비교할 때 두 모델의 학습 기간을 11-04~12-03으로 맞추고, 동일한 188개 정류소의 12-04~12-17 전체 2.0 실적을 공통 검증 정답으로 사용합니다.

### Jupyter에서 2.0 모델 재학습과 예측

위 셀에서 확인한 학습 표 `training_data`와 검증 보고서 `report`를 함께 넘깁니다. 최초 학습에는 연속 15일 이상이 필요합니다.

```python
from utils.live_model_pipeline import run_live_model_update
from utils.demand_predictor import run_demand_prediction

metadata = run_live_model_update(training_data, report)
display(metadata["rental_metrics"], metadata["return_metrics"])

# model_date는 학습 종료일 다음 날입니다. 예측할 운영일을 직접 지정해도 됩니다.
forecast = run_demand_prediction(
    start_date=metadata["model_date"], model_generation="2.0"
)
display(forecast.head())
```

기존과 같은 정류소·시간대·요일 입력 및 Random Forest 설정을 사용합니다. 마지막 14일은 검증에 사용하며, 대여·반납 각각의 MAE, RMSE, R²를 저장합니다. 그 뒤 전체 기간으로 최종 모델을 학습합니다. `models/live_v2/<model_version>/metadata.json`에는 선행일을 포함한 원천 수집 대상 기간, 검증용 학습 기간, 검증 기간, 최종 학습 기간, 정류소 수와 학습 행 수를 기록합니다.

단일 날짜 예측은 대시보드가 조회하는 `outputs/prediction_results/demand_forecast_YYYYMMDD.csv`에 저장됩니다. 1.0은 기존 `models/latest.json`에서 읽으며, `model_generation="1.0"` 또는 기존 호출로 비교할 수 있습니다. 같은 날짜의 두 예측을 함께 보관하려면 비교용 실행에 `output_path="outputs/comparison/forecast_v1.csv"`처럼 별도 경로를 지정하세요.

### 기상·최근 이용량 수요 예측 실험

실험은 2026-09-19~12-03의 학습 데이터와 12-04~12-17의 검증 데이터를 사용합니다. 기존 RF, RF + 기상, RF + 최근 이용량, RF + 기상 + 최근 이용량과 직전 7일 동일 시간대 이동 평균을 비교합니다. RF 하이퍼파라미터는 기존 설정을 그대로 사용합니다. 기상이 완비된 공통 행에서 대여·반납을 각각 평가하고 MAE, RMSE, R², 평균 편향(예측−실제)을 출력합니다. 양의 편향은 과대 예측을 뜻합니다.

시간 구간을 이미 조정한 `_hourly.csv`는 KST `기준_날짜`와 `기준_시간대`로 결합하며 강수량에 추가 이동을 적용하지 않습니다. 기상 변수 중 하나라도 결측인 시간대를 모든 모델의 공통 표본에서 제외합니다. 비수치나 이상 범위가 있으면 실험을 중단합니다. 기온(°C), 시간 강수량(mm), 풍속(m/s), 습도(%)의 점검 범위는 각각 −50~60, 0~300, 0~100, 0~100입니다.

프로젝트 루트의 Jupyter에서 실행합니다. 기존 노트북에서 실험 모듈을 불러온 경우도 아래처럼 재로드할 수 있습니다.

```python
from importlib import reload
import pandas as pd
from utils import weather_demand_experiment as experiment

reload(experiment)

demand = pd.read_csv("outputs/live_training/live_training_20260919_20261217.csv")
weather = pd.read_csv("outputs/weather/gangseo_weather_20260919_20261217_hourly.csv")
roster = pd.read_csv("outputs/station_ids_v2.csv", dtype="string")["station_id"].str.strip()
station_ids = set(roster.dropna()) - {""}
assert len(roster) == len(station_ids) == 188

result = experiment.run_weather_experiment(
    demand, weather, station_ids=station_ids,
    rainfall_interval="already_aligned", expected_experiment_rows=401_568,
)
display(result.metrics)
result.figure.show()
```

최근 이용량은 정류소별 24시간 전과 168시간 전 대여·반납 건수입니다. 이동 평균은 직전 7일의 동일 정류소·시간대 실적 평균입니다. 둘 다 기상 결측을 제외하기 전의 전체 이용 데이터에서 계산합니다. RF 학습 초반의 이력 미확보 값은 고정값 `-1`로 표시합니다. 검증은 일 단위 순차 예측을 가정하므로 앞선 검증일의 이용 실적은 다음 날의 입력에 포함될 수 있습니다. RF 학습에는 12-03까지의 실적만 사용합니다. 실제 운영에서는 예측 시점에 입수한 예보와 그때까지 집계된 이용량으로 별도 검증해야 합니다. 이 실험의 표와 그래프에는 과거 실측 기상 기반 검증이라고 표시합니다.

### Jupyter에서 RF + 기상 + 최근 이용량 최종 학습

Windows의 프로젝트 루트에서 아래 셀만 실행합니다. `shutdown_after_success=True`는 저장 검증 직후 Windows 정상 종료를 요청하므로 실행 전에 열려 있는 작업을 저장하세요. 종료 없이 학습하려면 `False`로 바꾸면 됩니다.

```python
from utils.weather_model_training import train_weather_candidate

result = train_weather_candidate(
    demand_csv="outputs/live_training/live_training_20260919_20261217.csv",
    weather_csv="outputs/weather/gangseo_weather_20260919_20261217_hourly.csv",
    station_csv="outputs/station_ids_v2.csv",
    evaluation_csv="outputs/experiments/weather_model_metrics_20261221.csv",
    version="rf-weather-lags-20261217",
    batch_size=15,
    shutdown_after_success=True,
)
```

대여·반납 Random Forest 두 개를 2026-09-19~12-17의 기상 완비 401,568행으로 학습합니다. 정류소 188개, 강수 시간 정렬, 24·168시간 이용량 변수, RF 설정과 트리 300개를 기존 실험에서 이어갑니다. 15개 트리를 추가할 때마다 모델별 진행률, 경과 시간과 남은 학습 시간을 출력합니다. 저장과 검증 시간은 남은 학습 시간에 포함되지 않습니다.

산출물은 `models/weather_lags_candidate/rf-weather-lags-20261217/` 아래에 저장합니다.

- `rental/rental_rf.joblib`, `return/return_rf.joblib`은 전처리를 포함한 최종 모델입니다. 각 모델의 저장과 예측 검증을 마친 뒤 다음 모델을 학습합니다.
- `training_settings.json`에 입력 파일 해시, 기간, 행 수, 입력변수, 모델 설정과 라이브러리 버전을 기록합니다.
- `evaluation_metrics.csv`에는 기존 실험의 12-04~12-17 홀드아웃 결과 중 선정 모델의 대여·반납 두 행을 보관합니다. 이 지표는 과거 실측 기상으로 계산한 결과입니다. 전체 기간으로 재학습한 모델과 실제 예보를 쓰는 운영 환경의 성능 평가는 별도로 진행합니다.
- `manifest.json`은 두 모델과 평가·설정 파일을 검증한 뒤 저장합니다. 현재 운영 모델 경로는 별도로 유지합니다.

중단 후 같은 셀을 같은 `version`으로 실행하면 검증된 모델을 재사용하고, 미완료 모델만 처음부터 학습합니다. 입력과 설정이 달라진 실행은 새 `version`을 지정하세요. 학습, 저장 또는 최종 검증에 실패하면 오류를 출력하고 종료를 요청하지 않습니다.

### Jupyter에서 기상·최근 이용량 후보 예측 검증

프로젝트 루트의 학습 환경에서 실행합니다. `KMA_API_KEY`, `NEON_DATABASE_URL`을 설정하고 `KMA_FORECAST_RAINFALL_LABEL`에는 검증한 PCP 시간 구간 표기(`start` 또는 `end`)를 지정합니다. 이미 정렬되어 Neon에 저장된 예보는 추가 시각 이동 없이 사용합니다. Neon 연결은 읽기 전용입니다.

```python
from utils.weather_demand_predictor import (
    benchmark_candidate_models,
    run_weather_candidate_prediction,
)

result = run_weather_candidate_prediction()  # KST 오늘, 아직 끝나지 않은 시간대
display(result.forecast.head())
display(result.audit.groupby(["model_version", "weather_status", "lag_24h_status", "lag_168h_status"]).size())
display(result.profile)
print(result.as_of, result.forecast_path)

# API나 DB 연결 없이 두 후보 파일의 로딩만 측정하는 경우
# display(benchmark_candidate_models())
```

기상은 발표·수신 시각이 확정된 예보를 사용합니다. Neon 예보에는 저장 시각도 적용합니다. 최신 예보의 기온·강수량·풍속·습도나 강수 구간이 유효하지 않으면 앞선 발표 회차의 완전한 예보를 찾습니다. 완전한 예보를 확보하지 못한 시간대는 기존 2.0 RF로 대체합니다. 해당 대체 모델이 예측 시점 기준으로 유효한 정류소를 포함해야 합니다.

최근 이용량은 24시간·168시간 전의 정류소별 대여·반납입니다. Neon에서는 각 발생일과 전날의 모든 원본 슬롯이 예측 기준 시각까지 수집됐는지 확인합니다. 완결된 범위에서는 집계 행이 없는 경우 0을 적용합니다. 범위가 미완결이거나 해당 시간대가 아직 끝나지 않았으면 학습에 사용한 `-1`을 적용합니다. Neon 이용 이력은 슬롯을 재수집할 때 현재 집계를 교체합니다. 과거 재현 시 기준 시각 뒤에 교체된 슬롯은 제외하므로 당시 집계의 일부를 복원할 수 없습니다.

`as_of`에 과거의 시간대 포함 시각을 전달하면 Neon에 보관된 시점별 입력만 사용합니다. 재현 CSV는 기본적으로 `weather_candidate/replay/`에 저장됩니다. 현재 예측은 `outputs/prediction_results/weather_candidate/demand_forecast_YYYYMMDD.csv`에 기존과 같은 컬럼으로 저장합니다. 같은 폴더의 `_audit.csv`에 사용한 모델, 예보 발표·수신 시각, 이용 이력과 대체 사유를 기록하고, `_profile.csv`에 모델별 로딩·예측 시간과 메모리를 남깁니다.

### Jupyter에서 후보 예측부터 운영 대응안까지 통합 검증

운영 대시보드는 최신 재고 관측일의 후보 예측 파일을 사용합니다. Jupyter에서 검증하려면 아래 셀을 실행합니다. 운영 어댑터는 선택일의 최신 Neon 스냅샷 한 건으로 시작합니다. 첫 시간대에 남은 비율을 적용한 뒤 기존 반올림 규칙으로 정수화하고, 대여를 먼저 처리한 뒤 반납과 미충족 대여를 계산합니다. 관측된 0대도 유효하며 관측이 없는 정류소는 실시간 전망과 대응안에서 제외합니다.

후보 예측의 하한·상한은 직전 7개 KST 날짜의 실제 재고 이력을 기존 IFI 방식으로 계산합니다. 같은 정류소·시간대에 관측이 여러 건이면 마지막 관측을 사용합니다. 부족·초과 순위, 프로모션 단계와 직접 재배치는 기존 규칙을 따릅니다. 전망은 관측 시간대부터 연속된 예측이 있을 때 계산합니다.

```python
from utils.live_operations_runner import run_candidate_live_operations

run = run_candidate_live_operations(stage=3)  # 오늘 예측 생성 → Neon 조회 → 대응안 계산

# 검증한 후보 CSV를 재사용할 경우 위 호출 대신 아래 호출을 사용합니다.
# run = run_candidate_live_operations(
#     target_date="2026-12-21",
#     prediction_path="outputs/prediction_results/weather_candidate/demand_forecast_20261221.csv",
#     stage=3,
# )

print("관측", run.observed_at, "재고 확인", len(run.latest_stock), "미확인", run.unconfirmed_station_ids)
print(run.bounds_basis, "계산 가능한 시간대", run.available_hours)
for message in run.messages:
    print(message)

keys = ["대여소_ID", "기준_시간대"]
assert not run.projection.duplicated(keys).any()
assert set(run.projection["대여소_ID"]).isdisjoint(run.unconfirmed_station_ids)
display(run.projection.head())
if run.response is not None:
    print("대응 시간대", run.response_hour, "조치 전·프로모션 후·재배치 후 하한 미달 수량",
          *(run.response[key] for key in ("baseline_shortage", "after_promotion", "after_relocation")))
    display(run.response["promotion"], run.response["relocation"])
```

`hour=`를 지정하면 해당 시간대의 대응안을 계산합니다. 생략하면 필요한 재고·예측·적정 범위를 갖춘 첫 시간대를 사용합니다.

로컬 Windows에서 실제 후보 파일을 한 개씩 읽은 결과, 대여 2.517GiB와 반납 2.514GiB 파일의 로딩은 각각 1.76초, 1.75초였습니다. 해시 확인은 각각 1.66초, 1.72초였으며 로딩 직후 프로세스 RSS는 약 2.71GiB, Windows가 측정한 프로세스 전체 최고 작업 집합은 5.21GiB였습니다. 이 값은 실행 환경과 디스크 캐시 상태에 따라 달라집니다.

운영 성능은 실제 수신한 예보와 그 시점까지 완결된 이용량을 기록해 기준 RF와 시간순으로 비교합니다. MAE·RMSE·R²·편향과 함께 예보 대체율 및 이용량 미확인율을 추적합니다. 용량을 줄이는 후속 비교에서는 트리 개수, 최대 깊이, 잎당 최소 샘플 수에 따른 정확도·파일 크기·최고 메모리·로딩 시간을 함께 비교합니다. 압축은 저장 및 전송 용량을 줄일 수 있으며, 추론 메모리는 별도로 측정합니다. 현재 후보를 사용할 때는 모델을 한 개씩 읽는 로컬 예측 프로세스에서 CSV를 생성하고 대시보드는 CSV를 읽습니다.

### 운영 후보용 기상 수집 검증

관측은 기상청 API허브 AWS 정시자료의 강서(404), 예보는 `getVilageFcst` 격자 (57, 127)를 사용합니다. Jupyter 커널에서 `KMA_API_KEY` 환경 변수를 설정하고 아래 셀로 API 결과를 확인합니다. `fetch_aws_hour`와 `fetch_forecast`는 Neon에 연결하지 않습니다.

```python
from dataclasses import asdict
from datetime import datetime, timedelta
import pandas as pd
from utils.kma_weather import KST, fetch_aws_hour, fetch_forecast, latest_forecast_issue, load_kma_api_key

now = datetime.now(KST)
observed_at = (now - timedelta(minutes=15)).replace(minute=0, second=0, microsecond=0)
issued_at = latest_forecast_issue(now)
target_start = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
key = load_kma_api_key()
rainfall_label = None  # 습윤 예보 또는 원천 정의로 확인한 후 "start" 또는 "end"를 지정

observation = fetch_aws_hour(key, observed_at)
display(asdict(observation))
if rainfall_label is not None:
    forecast = fetch_forecast(key, issued_at, target_start, rainfall_label=rainfall_label)
    display(pd.DataFrame(asdict(row) for row in forecast))
```

AWS `RN_HR1`의 누적 시작 시각차가 60분이면 관측 직전 1시간으로 기록합니다. 시각차가 누락되거나 맞지 않는 관측은 구간 미확인으로 표시합니다. 예보 PCP의 구간 표기는 설정으로 관리합니다. 예를 들어 종료 기준이면 01:00에 표시된 PCP를 00:00~01:00에 연결하고, 기온·풍속·습도의 대상 시각은 그대로 유지합니다. 주어진 무강수 샘플만으로는 이 표기 기준을 판별할 수 없습니다. 이전에 전처리한 기상 CSV에는 이 수집 단계의 시간 정렬을 다시 적용하지 않습니다.

`강수없음`은 0으로 처리합니다. `1mm 미만`, `30~50mm`, `50mm 이상`과 적설 범주에는 원문·유형·범위를 보관합니다. 대표값은 각각 절반, 중간값, 하한으로 정합니다. 미량, 정성 표기, 값이 없는 항목은 수치 미확인 상태로 보존합니다. 빈 칸이나 대시는 무강수라는 확인 없이 0으로 채우지 않습니다.

실제 Neon 검증을 승인한 뒤에 아래 셀을 실행합니다. 초기화는 `gorufleet_weather` 스키마의 관측, 예보, 수집 이력 테이블만 생성합니다. 대상 시각, 발표 시각, 실제 API 수신 시각과 DB 저장 시각을 구분합니다. 같은 값의 재수집은 기존 버전을 유지하고, 정정된 값은 새 버전으로 추가합니다. 실패한 요청은 같은 인수로 다시 실행할 수 있습니다.

```python
from utils.live_operations import load_neon_database_url
from utils.weather_storage import (
    initialize_weather_database, collect_and_store_observation, collect_and_store_forecast,
)

assert rainfall_label in {"start", "end"}
database_url = load_neon_database_url()
initialize_weather_database(database_url)
display(collect_and_store_observation(database_url, key, observed_at))
display(collect_and_store_forecast(
    database_url, key, issued_at, target_start, rainfall_label=rainfall_label,
))
```

Vercel 자동화는 `/api/collect_live`에서 따릉이와 기상을 함께 수집합니다. 기존 기상 전용 경로는 로컬 프로젝트에서 독립 검증용으로 사용할 수 있습니다.

### 재고 관측과 운영 대응안

대시보드는 한국 표준시 기준 최근 7일 중 데이터가 있는 최신 날짜를 기본으로 표시합니다. 선택일의 최신 재고와 00시 초기 재고를 각각 보여 줍니다. 00시 초기 재고는 정확한 자정 관측이나 기존 날짜별 재고 이력 파일에서 읽습니다. 운영 중 전망은 최신 관측에서 이어지며, 정각 이후 관측이면 첫 시간대 수요를 남은 시간 비율로 적용합니다.

적정 범위는 같은 날짜의 기존 운영 결과 또는 직전 재고 관측과 기존 IFI 기준으로 산출합니다. 대응안은 기존 프로모션 정책을 적용한 뒤 남은 부족·초과량에 차량 재배치 정책을 적용한 시뮬레이션입니다. 재고나 예측·적정 범위가 누락된 경우 화면에서 확인할 수 있습니다.

2.0은 운영일 직전 7일의 `stock_snapshots`에서 해당 정류소·시간대의 가장 최근 실측을 먼저 사용합니다. 로컬 자동 예측 작업은 전망에 필요한 시간대와 정확한 00시 재고의 공백을 확인합니다. 실행당 최대 8개 과거 시간대를 `bikeListHist`로 조회해 완결된 응답을 `public.stock_history_slots`에 별도로 저장합니다. 보완 관측과 기존 CSV는 Neon 실측이 없는 경우에 사용합니다. 보완 관측은 최신 현재 재고를 결정하지 않습니다. 저장 성공 슬롯은 재사용하고, API가 자료를 제공하지 않거나 실패한 슬롯은 다음 실행에서 재시도할 수 있습니다. 분포와 대응 정책은 기존 기준을 적용합니다. [서울시 시간대별 대여소 운영현황](https://data.seoul.go.kr/dataList/OA-20447/A/1/datasetView.do)

로컬 자동 실행과 Jupyter의 `run_candidate_live_operations()`는 같은 보완 절차를 사용합니다. Jupyter에서 기존 예측 CSV를 지정하면 모델을 다시 로드하지 않고 실측부터 대응안까지 검증할 수 있습니다. 기존 저장 이력만으로 확인할 때는 `backfill_stock_history=False`를 지정합니다. 최초 보완 실패 메시지에 DB 권한 오류가 있으면 로컬 작업 계정의 `public.stock_history_slots` 생성·쓰기 권한을 확인합니다.

백필이 끝난 뒤 독립적으로 현재 재고를 점검하려면 `python -m utils.live_stock`을 실행합니다. 기존 `stock_snapshots` 테이블에 `bikeList` 전체 페이지에서 매칭된 강서구 재고를 저장합니다.

#### Jupyter에서 재고 페이지 검증

`bikeList`의 `list_total_count`는 페이지 건수입니다. 1,000행씩 조회하고, 정상 응답의 실제 행 수가 1,000행보다 작아지면 수집을 완료합니다. 각 페이지의 응답 코드와 보고 건수를 검증합니다. 이후 페이지 오류, 반복된 전체 페이지 또는 설정한 상한까지 정상 종료가 없으면 해당 조회를 실패 처리합니다. `INFO-200`은 재고 스냅샷 완결의 근거로 사용하지 않습니다. 중복 정류소는 한 번만 계산하고, 수량이 서로 다른 경우 해당 정류소를 미확인으로 표시합니다.

아래 셀은 서울시 API만 읽습니다. 기존 학습 대상 188개로 매칭 결과를 확인할 수 있습니다.

```python
from importlib import reload
import pandas as pd
from utils import live_data_probe
from utils.live_operations import load_seoul_api_key

reload(live_data_probe)
roster = pd.read_csv("outputs/station_ids_v2.csv", dtype="string")["station_id"].str.strip()
station_ids = set(roster.dropna()) - {""}
assert len(roster) == len(station_ids) == 188

snapshot = live_data_probe.fetch_bike_stock_snapshot(
    load_seoul_api_key(), station_ids, max_pages=20,
)
print("페이지별 행 수", snapshot.page_sizes)
print("전체 고유 정류소", snapshot.unique_station_count, "중복 행", snapshot.duplicate_rows)
print("확인", len(snapshot.stocks), "미확인", len(snapshot.unconfirmed_station_ids))
display(pd.DataFrame({
    "정류소_ID": sorted(station_ids),
    "재고": pd.array([snapshot.stocks.get(station) for station in sorted(station_ids)], dtype="Int64"),
}).set_index("정류소_ID").loc[["ST-1069", "ST-2555"]])
```

실시간 프로모션과 직접 재배치는 선택일의 최신 스냅샷에서 재고가 확인된 정류소에만 적용합니다. 확인된 0대는 비교와 추천에 사용할 수 있습니다. ST-1069와 ST-2555의 공식 운영 중단 여부는 미확인 상태입니다. 두 정류소는 학습 목록에 유지하며, 실시간 추천 자격은 매번 최신 재고 확인 결과로 결정합니다.

### Neon 테이블

| 테이블 | 기본 키 | 용도 |
| --- | --- | --- |
| `collection_slots` | `(source_date, source_hour)` | API 조회 성공 시각·원본 행 수 |
| `slot_events` | `(source_date, source_hour, event_date, event_hour, station_id, event_type)` | 강서구 대여·반납 시간대 집계 |
| `stock_snapshots` | `(observed_at, station_id)` | 전체 페이지에서 확인된 최신 정류소 재고 |
| `stock_history_slots` | `observed_at` | `bikeListHist` 보완 시간대의 정류소별 재고와 시도 결과 |

### 검증 상태

2026-12-17 노트북 검증에서는 24/24 API 시간대를 저장했고, 원본 76,798행에서 강서구 대여·반납 19,619건을 집계했습니다. 03시 재조회분은 원본 166행·집계 24건, 23시 재조회분은 원본 2,113행·집계 473건이었으며, 23시를 다시 저장해도 473건으로 유지됐습니다.

### Vercel 자동 수집

`gorufleet-hourly-collection`은 매시 **15분 KST**에 `GET /api/collect_live`를 예약합니다. 기상청 발표 및 AWS 정시자료의 초기 반영 대기 시간을 15분으로 두었습니다. Vercel Schedules는 공개 베타입니다. Hobby는 최대 15분의 시작 시각 편차가 있으며, 팀 기준 결제 기간당 5,000회 한도에서 시간당 실행을 지원합니다. 31일 동안 시간당 한 번씩 실행하면 744회이며, Functions 리소스 한도는 별도로 적용됩니다. [Schedules 개요](https://vercel.com/docs/schedules) · [Cron 전환 및 실행 시간](https://vercel.com/docs/schedules/migrate-from-cron-jobs) · [플랜별 사용량](https://vercel.com/changelog/vercel-cron-jobs-will-migrate-to-schedules)

| 수집 항목 | 정기 실행 및 복구 |
| --- | --- |
| 대여·반납 | 직전 종료 4시간을 매번 재조회합니다. 페이지 간 전체 건수가 바뀌면 해당 응답을 폐기하고 시간 예산 안에서 첫 페이지부터 한 번 다시 조회합니다. 7일 내 미수집·빈 응답·최근 갱신 실패 시간대를 실행당 최대 2개 추가 조회합니다. 집계는 실제 발생 시각에 귀속되며 후속 빈 응답이 기존 성공 집계를 지우지 않습니다. |
| 실제 재고 | 매 실행 시간대에 전체 페이지가 확인된 재고를 저장합니다. 해당 시간대에 커밋된 관측이 있으면 재호출 시 재사용합니다. 재고 관측 실패 시간대는 미관측으로 남습니다. 최근 7일의 조회와 각 운영일의 과거 7일 비교에 필요한 원본 이력은 Neon에 계속 쌓이며 자동 삭제를 적용하지 않습니다. |
| AWS 실측 | 발표 대기 시간을 지난 최근 2개 시간대를 재조회합니다. 최근 7일 중 관측이 없거나 완전한 값이 아직 확인되지 않은 시간대를 최대 2개 더 조회합니다. 정시 응답의 `RN_HR1`은 관측 시각에 끝나는 직전 1시간 강수량입니다. 실제로 보고된 무강수 0과 결측값을 구분하고, 누락 항목과 강수 구간 오류는 단계별 `quality_counts`에 기록합니다. |
| 단기예보 | 확인 가능한 최신 발표 회차에서 현재 시간부터 24시간을 저장합니다. 발표·대상·실제 수신 시각과 수정 이력을 보존합니다. 수집 중단 때의 수신 시각은 복원할 수 없습니다. |

누락 복구는 아직 재조회하지 않은 최신 시간대를 우선하고, 이후에는 가장 오래전에 시도한 순서로 순환합니다. 네 항목의 실패는 독립적으로 기록합니다. `gorufleet_collection.runs`와 함수 로그에서 실행 시간대, 항목별 시각, 단계별 결과와 오류를 확인할 수 있습니다. 실행이 정상 종료되면 전체 성공은 HTTP 200과 `success`, 일부 유효한 수집 결과만 확보한 경우는 HTTP 200과 `partial`로 기록합니다. 확인된 빈 이용 시간대도 정상 수집 결과로 봅니다. 유효한 결과가 없으면 HTTP 503과 `failed`를 반환하고, 실행 기록을 남길 수 없는 연결 오류나 예상 밖 실행 오류에는 HTTP 500을 반환합니다. 동시에 도착한 요청과 같은 시간대의 완료 재요청은 각각 `overlap`과 `duplicate`로 반환합니다. 함수가 중단되면 다음 실행에서 남은 `running` 기록을 `interrupted`로 정리합니다.

#### 환경 변수

| 변수 | 값 |
| --- | --- |
| `SEOUL_OPENAPI_KEY` | 대여·반납 이력과 `bikeList`에 사용할 서울 열린데이터광장 키 |
| `NEON_DATABASE_URL` | 대상 Neon 브랜치에 읽기·쓰기가 가능한 연결 문자열 |
| `KMA_API_KEY` | 강서(404) AWS 정시자료와 격자 (57, 127) 단기예보용 기상청 키 |
| `KMA_FORECAST_RAINFALL_LABEL` | 예보 시간의 강수 구간 표기를 검증한 뒤 `start` 또는 `end` 지정 |
| `CRON_SECRET` | 임의의 인증 문자열. Vercel이 예약 요청에 Bearer 헤더로 전송합니다. |

#### 배포 및 실행 확인

1. 로컬 터미널의 `NEON_DATABASE_URL`에 Neon 테스트 브랜치 연결 문자열을 설정하고 테이블을 준비합니다. 기존 따릉이·기상 테이블이 있는 브랜치에는 마지막 명령만 실행합니다.

   ```powershell
   python -m utils.live_operations init-db
   python -c "from utils.live_operations import load_neon_database_url; from utils.weather_storage import initialize_weather_database; initialize_weather_database(load_neon_database_url())"
   python -m utils.scheduled_collection init-db
   ```

2. 배포용 폴더를 새로 생성한 뒤 기존 수집 전용 Vercel 프로젝트에 연결합니다. 이 폴더에는 서울시 정류소 마스터, 수집 코드와 DB 드라이버만 포함됩니다. 약 5GB의 모델, 예측 CSV, 노트북과 Streamlit 비밀 파일은 폴더에 포함되지 않습니다. 배포할 때마다 새 폴더 경로를 지정합니다. [Vercel Python 런타임](https://vercel.com/docs/functions/runtimes/python)

   ```powershell
   python -m scripts.stage_vercel_collector outputs/vercel-collector-preview
   Push-Location outputs/vercel-collector-preview
   npx vercel@latest link
   ```

3. Vercel 프로젝트의 **Settings → Environment Variables**에 위 다섯 변수를 등록합니다. 기존 배포가 있는 프로젝트에서는 Preview에 테스트 DB 연결 문자열을 설정한 뒤 `npx vercel@latest deploy`를 실행합니다. **Observability → Schedules**에서 해당 배포의 `gorufleet-hourly-collection`을 찾아 활성화하고 **Run Schedule**로 실행합니다. 새 프로젝트의 첫 배포는 Production 환경을 사용하므로 첫 검증 때는 Production에도 테스트 DB 연결 문자열을 지정합니다. 검증이 끝나면 운영 DB의 기록 테이블을 초기화하고 Production 변수를 실제 운영 값으로 설정한 뒤 `npx vercel@latest deploy --prod`로 배포합니다. 기존 레거시 Cron 또는 기상 단독 예약이 다른 프로젝트에서 실행 중이면 인계 시 중지합니다. [Vercel 배포 환경](https://vercel.com/docs/deployments/environments) · [Schedules 시작하기](https://vercel.com/docs/schedules/quickstart)

4. 수동 실행 결과와 그다음 예약 실행 기록을 각각 대조합니다. KST 실행 시간, 네 수집 항목의 결과, 최신 재고·실적·기상의 실제 저장을 확인합니다. 동일 시간대 재실행에서 완료 시 `duplicate`, 진행 중에는 `overlap`을 확인합니다. 실행 응답이 200이어도 본문과 Neon 기록의 `status`를 확인합니다. `partial`·`failed` 또는 함수 시간 초과가 있으면 다음 시간대의 복구 기록과 기존 스냅샷 보존을 함께 확인합니다.

   ```sql
   SELECT run_hour AT TIME ZONE 'Asia/Seoul' AS run_hour_kst,
          status, started_at, finished_at, steps
   FROM gorufleet_collection.runs
   ORDER BY run_id DESC
   LIMIT 10;
   ```

계정에서 Schedules 베타를 사용할 수 없으면 레거시 Hobby Cron은 일일 실행만 지원합니다. 이 경우 기존 머신의 시간당 작업에서 인증 헤더를 넣어 같은 경로를 호출할 수 있습니다. 유료 플랜 전환은 별도 결정입니다. [레거시 Cron 플랜 제한](https://vercel.com/docs/schedules/cron-jobs/usage-and-pricing)

#### 로컬 예측 및 운영 분석 자동 갱신

모델 파일이 있는 Windows 호스트에서 Streamlit과 로컬 예측 작업을 별도 터미널에 실행합니다. Vercel 수집기의 Production과 동일한 Neon 브랜치 및 DB의 연결 문자열을 `.streamlit/secrets.toml`의 `NEON_DATABASE_URL`에 설정하거나 두 터미널이 공유하는 동일한 환경 변수를 사용합니다. `python -m utils.live_operations check-db`는 연결 문자열을 출력하지 않고 운영 대상 코드와 수집 기록 테이블의 존재를 표시합니다. 이 코드를 재배포 후 Vercel 수집 응답의 `database_target`, 예측 작업 로그, Streamlit 시스템 설정과 대조합니다.

```powershell
python -m utils.live_refresh --watch
# 별도 터미널에서 실행
python -m streamlit run app.py
```

`python -m utils.live_refresh`는 한 번만 확인합니다. 감시 모드는 기본 60초마다 최신 완료 수집을 확인합니다. 호스트가 켜져 있고 두 프로세스에 파일 접근 권한이 있어야 합니다. 모델을 별도 클라우드에 호스팅하는 작업은 향후 개선 항목입니다.

작업은 재고가 성공한 최신 `success` 또는 `partial` 실행을 고릅니다. 현재 KST 시간대에 실제 재고가 관측되고 같은 시간대에 수집이 끝나면 수집 종료 시각을 예측 입력 마감으로 사용합니다. 새 예측이 관측 시간대부터 이어질 때만 운영 결과를 교체합니다. 시간대가 먼저 바뀌면 다음 재고 수집이 완료될 때까지 마지막 정상 분석과 그 관측·분석 시각을 표시합니다. 완료된 수집 실행은 다시 예측하지 않습니다. 예측 작업은 동시에 하나만 실행하며, 동일 실행의 모델 오류는 10분 간격으로 다시 확인합니다.

예측 CSV, 감사 파일, 재고·실적·기상 입력 스냅샷을 `outputs/prediction_results/weather_candidate/scheduled/`에 함께 발행합니다. 같은 날 이전 시간대의 예측은 보존됩니다. Streamlit의 운영 대시보드, 상세 현황, 프로모션, 직접 재배치와 AI 운영 보고서는 같은 발행 결과를 읽습니다. 작업을 실패하거나 중단하면 이전에 완료된 발행 결과를 사용합니다. 시스템 설정에서 수집 ID, 예측 입력 마감과 작업 상태를 확인할 수 있습니다.

기상 정보가 비면 기존 대체 모델을 사용하고, 최근 이용량의 수집 완전성을 확인할 수 없으면 학습에 사용한 미확인 값을 적용합니다. 당일 lag 가용성과 모델 대체 여부는 예측 감사 CSV에서 확인합니다. 시스템 설정의 MAE, RMSE, R²는 과거 실측 기상 기반 검증 지표입니다.

**검증 범위** · 전체 자동화 테스트와 공식 Vercel 설정 스키마 검증을 통과했습니다. 합성 API 응답과 로컬 PostgreSQL 17로 동시 실행 차단, 중단 기록 처리, 부분 실패 재시도, 재고 재사용, 실적·예보 중복 방지를 확인했습니다. Vercel 계정 연결, 실제 배포·예약 실행, 운영 DB 초기화, 모델 호스트의 자동 실행 연결은 배포 환경에서 검증할 항목입니다.

---

<details>
<summary><h2>6. 프로젝트 한계 및 향후 개선 방향</h2></summary>

GoruFleet은 공공자전거 데이터를 활용해 PM 운영사의 재고 균형 관리 과정을 구현한 MVP입니다. 실제 운영 환경과 데이터 구조가 다르기 때문에 일부 기능은 가정한 조건을 기반으로 설계했으며, 향후 다음 방향으로 개선할 수 있습니다.

### 1. 데이터 범위 및 적용 지역의 한계

현재는 민간 PM 운영사의 실제 운영 데이터를 확보하기 어려워 서울시 따릉이 데이터를 대체 데이터로 활용했습니다. 또한 분석 범위를 강서구로 한정했기 때문에 실제 PM 운영 환경에서 발생하는 다양한 지역적 특성과 운영 패턴을 충분히 반영하지 못합니다.

**향후 개선 방향:** 강서구와 인접한 행정구를 시작으로 분석 지역을 단계적으로 확대하고, 지역별 이용 패턴과 재고 불균형 특성을 비교해 적용 범위를 넓힐 계획입니다. 실제 운영 데이터가 적법한 절차를 통해 확보되는 경우에는 별도의 검증을 거쳐 현장 적용 가능성을 평가할 수 있습니다.

### 2. 수요 예측 및 프로모션 정책 고도화

현재 수요 예측은 대여소별 과거 이용량, 시간대, 요일 정보를 중심으로 구성했습니다. 기상·공휴일·행사 등 외부 요인을 충분히 반영하지 못했으며, 프로모션 참여율도 실제 참여 데이터가 아닌 가정값을 사용합니다. 따라서 예측 결과와 프로모션 시뮬레이션은 운영 의사결정을 지원하기 위한 참고 자료이며, 실제 참여율이나 운영 비용 절감 효과를 검증한 결과는 아닙니다.

**향후 개선 방향:** 추가로 활용할 수 있는 외부 변수를 검토하고, 검증 데이터 기준으로 변수별 예측 성능을 비교할 계획입니다. 또한 지역·시간대별 재고 불균형 수준에 따라 보상 수준을 차등 적용하고 예산 한도를 반영하는 방식으로 프로모션 정책을 고도화할 수 있습니다.

### 3. 재배치 작업 및 경로 최적화

현재 재배치 계획은 공급 대여소와 수요 대여소 간 거리를 기준으로 작업을 배정하는 탐욕적 매칭 방식입니다. 이후 두 대의 차량에 작업을 배정하고 Kakao Mobility API의 추천 경로를 활용하지만, 차량의 출발·복귀 거점이나 전체 작업을 아우르는 최적 경로까지 고려하지는 않습니다.

**향후 개선 방향:** 차량별 출발지와 복귀지를 포함하고, 여러 작업 지점을 하나의 경로로 연결하는 차량 경로 최적화 알고리즘을 적용할 수 있습니다. 이때 작업 우선순위, 차량별 적재량, 이동 거리 등을 함께 고려해 실제 현장 운영에 적합한 재배치 계획으로 발전시킬 수 있습니다.

### 4. 비거치형 PM 운영 환경으로의 확장

현재 GoruFleet은 대여·반납 거점이 정해진 대여소 기반 공공자전거 운영 구조를 전제로 합니다. 반면 비거치형 PM은 기기가 특정 대여소에 고정되지 않기 때문에 기존 대여소 단위의 재고 분석 및 재배치 방식을 그대로 적용하기 어렵습니다.

**향후 개선 방향:** H3 기반 공간 격자를 활용해 서비스 지역을 일정한 공간 단위로 구분하고, 격자별 수요와 기기 분포를 분석하는 방식으로 확장할 수 있습니다. 이를 위해서는 기기의 위치 정보와 주차 가능 구역 등 공간 관련 데이터가 함께 고려되어야 합니다.

### 5. AI 운영 보고서의 활용성 개선

현재 AI 운영 보고서는 Python에서 산출한 운영 지표와 분석 결과를 외부 LLM에 전달하고, 사전에 정의한 프롬프트와 보고서 구조에 따라 생성합니다. 따라서 운영 담당자가 필요로 하는 지표나 보고서 양식을 자유롭게 선택하는 데에는 한계가 있습니다.

**향후 개선 방향:** 운영 목적과 담당 업무에 따라 보고서 양식을 구분하고, 주요 KPI와 분석 항목을 선택할 수 있도록 발전시킬 계획입니다. 이를 통해 단순한 분석 결과 요약을 넘어 운영 담당자의 의사결정과 후속 조치에 직접 활용할 수 있는 보고 기능을 목표로 합니다.

</details>

---

<details>
<summary><h2>참고 자료</h2></summary>

### 시장 및 운영 환경

- [삼정KPMG, 마이크로 모빌리티 시장, 재도약을 위한 전략적 방향 (2025)](https://kpmg.com/kr/ko/insights/eri/2025/businessfocus-0730.html)
- 개인형 이동장치 대여 요금 분석 보고서 - 공유 킥보드 중심으로 — 한국소비자단체협의회 (2025.01)

### 선행 연구

- [공공 자전거 재배치 문제에 대한 동적 재고-경로 접근방법: 서울시 사례 연구](https://www.jkiie.org/_PR/view/index.php?aidx=49738&bidx=4466) — 고정윤, 김승택, 이정현, 이충목 (2026)
- [공유자전거 따릉이 재배치를 위한 실시간 수요예측 모델 연구](https://www.kci.go.kr/kciportal/landing/article.kci?arti_id=ART003013163) — 김유신 (2023)
- [공공자전거 이용패턴 분석을 위한 데이터마트 설계 및 구축 연구](https://kasba.or.kr/uploads/papers/NODE10611696.pdf) — 백가은, 조재희

### 데이터 및 API

- [서울시 공공자전거 대여정보](https://data.seoul.go.kr/dataList/OA-21229/F/1/datasetView.do)
- [서울시 공공자전거 대여소 마스터 정보](https://data.seoul.go.kr/dataList/OA-21235/S/1/datasetView.do)
- [Kakao Mobility Directions API](https://developers.kakaomobility.com/guide/navi-api/start.html)
- [Kakao Mobility 다중 경유지 길찾기 API](https://developers.kakaomobility.com/guide/navi-api/waypoints.html)

</details>


### 일일 기준 예측과 로컬 재시작

PC를 끄기 전 운영일 전날에 다음 명령을 실행합니다. 기본 대상은 KST 기준 내일입니다.

```powershell
python -m utils.daily_forecast
```

`outputs/prediction_results/weather_candidate/baseline/<DB 대상 코드>/YYYYMMDD`의
`manifest.json`에서 생성 시각, 입력 마감 시각, 모델 버전 및 출처별 행 수를 확인합니다.
`legacy_model`은 기상 입력을 사용할 수 없어 기존 모델을 적용한 행입니다.
전부 대체 모델이면 운영일 시작 전에 강수 구간을 확인하고
`python -m utils.daily_forecast --rainfall-label end --prefer-candidate`로 별도 결과를 생성할 수 있습니다.
종료 시각 기준일 때만 `end`를 사용하고 시작 시각 기준이면 `start`를 사용합니다.
기존 파일은 유지됩니다. 누락된 과거 예측은 소급 생성하지 않습니다.

PC를 다시 켜면 한 터미널에서 `python -m utils.live_refresh --watch --predict-every-hours 3`을,
다른 터미널에서 `python -m streamlit run app.py`를 실행합니다.
이 예시는 재고 관측 시각이 00·03·06시 등 3시간 간격일 때 예측을 갱신하고 그 사이에는 저장 예측을 재사용합니다.
사용 가능한 예측이 없으면 새로 예측합니다. 기본 간격은 1시간이며
`python -m utils.live_refresh --stock-only`는 모델 실행 없이 한 번 갱신합니다.
운영 DB 대상 코드가 다르면 이전 기록을 함께 사용하지 않습니다.

완료된 운영일은 `python -m utils.daily_forecast --save-case YYYY-MM-DD`에서 날짜를 바꿔 실행합니다.
전일과 당일 수집 및 시간대별 실적 검증을 통과하면 cases 폴더에 기준 예측과 입력 출처, 실적 및 수집 상태를 보관합니다.
실적 비교에는 대상 시간대 시작 전 생성이 확인된 예측만 사용합니다.

</details>
