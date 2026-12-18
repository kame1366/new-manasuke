import streamlit as st
from streamlit_navigation_bar import st_navbar

HOME_PAGE = "ホーム"
SETTINGS_PAGE = "学習設定"
PLAN_PAGE = "学習計画"
RECORDS_PAGE = "過去の記録"

PAGE_TARGETS = {
    HOME_PAGE: "app.py",
    SETTINGS_PAGE: "pages/01_learning_settings.py",
    PLAN_PAGE: "pages/02_plan.py",
    RECORDS_PAGE: "pages/03_today_and_results.py",
}

SETTINGS_TABS = {
    "targets": "学習タスク",
    "time": "学習できる時間",
    "archive": "アーカイブ・復元",
}


def open_settings(
    participant_id: str, section: str, *, current_page: str | None = None
) -> None:
    if section not in SETTINGS_TABS:
        return
    st.session_state[f"manasuke_learning_settings_section_{participant_id}"] = section
    if current_page == SETTINGS_PAGE:
        st.rerun()
    st.switch_page(PAGE_TARGETS[SETTINGS_PAGE])


def render_navigation(current_page: str) -> None:
    selected_page = st_navbar(
        list(PAGE_TARGETS),
        selected=(current_page if current_page in PAGE_TARGETS else None),
        styles={
            "nav": {
                "background-color": "#ffffff",
                "box-shadow": "0 1px 3px rgba(32, 48, 56, 0.12)",
                "width": "calc(100% - 4rem)",
            },
            "div": {
                "max-width": "64rem",
                "width": "100%",
            },
            "span": {
                "color": "#25314A",
                "font-family": "'Noto Sans JP', 'Yu Gothic', sans-serif",
                "font-size": "clamp(0.72rem, 2.4vw, 0.95rem)",
                "font-weight": "600",
                "padding": "0.5rem clamp(0.25rem, 0.8vw, 0.65rem)",
            },
            "active": {
                "background-color": "#E9ECFF",
                "color": "#5365D9",
            },
            "hover": {
                "background-color": "#F5F7FC",
            },
        },
        adjust=False,
    )
    st.html(
        """
        <style>
        header[data-testid="stHeader"] {
            display: none;
        }
        div[data-testid="stMainBlockContainer"] {
            padding-top: 0 !important;
        }
        </style>
        """
    )

    target = PAGE_TARGETS.get(selected_page)
    if target is not None and selected_page != current_page:
        st.switch_page(target)
