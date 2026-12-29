import streamlit as st


@st.fragment(run_every=60)
def public_status_sidebar():
    from datetime import datetime
    from utils.live_data_probe import KST
    from utils.public_snapshot import feed_status, manifest, pin_public_feed

    if pin_public_feed():
        st.rerun()
    info = manifest()
    st.caption(f"공개 데모 · 운영일 {info['day']} · 마지막 분석 {info['prepared_at'][:16].replace('T', ' ')} KST")
    _, warning = feed_status(datetime.now(KST))
    if warning:
        st.caption(warning)


def run_app(*, public=False):
    st.set_page_config(
        page_title="GoruFleet",
        page_icon="🚲",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.session_state["_public_demo"] = public

    menu = [
        st.Page("pages/live_dashboard.py", title="운영 대시보드", icon="📈", default=True),
        st.Page("pages/live_details.py", title="운영 상세 현황", icon="📊"),
        st.Page("pages/live_history.py", title="운영 이력 분석", icon="🗓️"),
        st.Page("pages/live_promotion.py", title="프로모션 시뮬레이션", icon="🎯"),
        st.Page("pages/live_relocation.py", title="직접 재배치 계획", icon="🚚"),
        st.Page("pages/ai_report.py", title="AI 운영 진단 보고서", icon="🤖"),
        st.Page("pages/settings.py", title="시스템 설정", icon="⚙️"),
    ]
    page = st.navigation(menu, position="hidden")

    st.sidebar.title("🚲 GoruFleet")
    st.sidebar.caption("PM 재고 균형 운영 솔루션")
    if public:
        with st.sidebar:
            public_status_sidebar()
    st.sidebar.divider()
    st.markdown(
        """
        <style>
        [data-testid="stSidebarHeader"] { height: 2.5rem !important; min-height: 0 !important; margin-bottom: 0rem !important; }
        [data-testid="stSidebarUserContent"] { padding-top: 0rem !important; }
        [data-testid="stSidebar"] a, [data-testid="stSidebar"] a p { font-size: 16px !important; }
        </style>
        """,
        unsafe_allow_html=True,
    )
    for item in menu:
        st.sidebar.page_link(item, label=item.title, icon=item.icon)

    page.run()
