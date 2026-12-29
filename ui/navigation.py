import streamlit as st
from streamlit_navigation_bar import st_navbar

HOME_PAGE = "ホーム"
CONTENTS_PAGE = "学習内容"
PAUSED_CONTENTS_LABEL = "休止中"
PLAN_PAGE = "学習計画"
RECORDS_PAGE = "過去の記録"

PAGE_TARGETS = {
    HOME_PAGE: "app.py",
    CONTENTS_PAGE: "pages/01_learning_settings.py",
    PLAN_PAGE: "pages/02_plan.py",
    RECORDS_PAGE: "pages/03_today_and_results.py",
}

SECTION_PAGES = {"targets": CONTENTS_PAGE, "archive": CONTENTS_PAGE, "time": PLAN_PAGE}
LEGACY_SETTINGS_PAGE = "学習設定"


def open_settings(
    participant_id: str, section: str, *, current_page: str | None = None, setup: bool = False,
) -> None:
    page = SECTION_PAGES.get(section)
    if page is None:
        return
    st.session_state[f"manasuke_learning_settings_section_{participant_id}"] = section
    if setup:
        st.session_state[f"plan-setup-{participant_id}"] = True
    if current_page == page:
        st.rerun()
    st.switch_page(PAGE_TARGETS[page])


def open_plan(participant_id: str, *, current_page: str, review: bool = False) -> None:
    st.session_state[f"plan-review-{participant_id}"] = review
    st.session_state[f"plan-page-request-{participant_id}"] = True
    if current_page == PLAN_PAGE:
        st.rerun()
    st.switch_page(PAGE_TARGETS[PLAN_PAGE])


def has_unsaved_learning_changes() -> bool:
    return any(
        key.startswith("learning-draft:") and key.endswith(":dirty") and st.session_state.get(key)
        for key in st.session_state
    )


def render_navigation(current_page: str) -> None:
    # A programmatic page change must not replay the previous navbar selection.
    if st.session_state.get("navigation-page") != current_page:
        st.session_state["navigation-visit"] = st.session_state.get("navigation-visit", 0) + 1
        st.session_state["navigation-page"] = current_page
    selected_page = st_navbar(
        list(PAGE_TARGETS),
        selected=(current_page if current_page in PAGE_TARGETS else None),
        styles={
            "nav": {
                "background-color": "#ffffff",
                "box-shadow": "0 1px 3px rgba(32, 48, 56, 0.12)",
                "width": "100%",
                "box-sizing": "border-box",
                "padding-inline": "clamp(0.3rem, 2vw, 2rem)",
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
        key=f"navigation-{st.session_state['navigation-visit']}",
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
        @media (max-width: 640px) {
            body:has(section[data-testid="stSidebar"][aria-expanded="false"])
                [data-testid="stToastContainer"] {
                top: auto !important;
                bottom: calc(4.25rem + env(safe-area-inset-bottom, 0px));
                max-width: calc(100vw - 2rem);
            }
            [data-testid="stToast"] {
                max-width: calc(100vw - 2rem);
            }
        }
        </style>
        """
    )

    if has_unsaved_learning_changes():
        st.html('<span data-manasuke-unsaved hidden></span>')
    st.html(
        """
        <script>
        if (!window.manasukeDraftWarning) {
            window.manasukeDraftWarning = true;
            window.addEventListener("beforeunload", (event) => {
                if (document.querySelector("[data-manasuke-unsaved]")) {
                    event.preventDefault();
                    event.returnValue = "";
                }
            });
        }
        </script>
        """,
        unsafe_allow_javascript=True,
    )

    target = PAGE_TARGETS.get(selected_page)
    if target is not None and selected_page != current_page:
        st.switch_page(target)
