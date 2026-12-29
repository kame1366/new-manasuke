from __future__ import annotations

import json
import logging
import sqlite3

import streamlit as st
from streamlit.components.v2 import component

from repositories.participant_repository import ParticipantRepository
from services.account_service import SESSION_LIFETIME, AccountService
from ui.runtime import get_db_path

SESSION_AUTHENTICATED = "manasuke_account_authenticated"
SESSION_PARTICIPANT_ID = "manasuke_login_id"
SESSION_COOKIE = "manasuke_session"
_SESSION_TOKEN = "manasuke_session_token"
_COOKIE_UPDATE = "manasuke_session_cookie_update"

logger = logging.getLogger(__name__)


def _read_browser_cookie() -> str | None:
    # Some reverse proxies forward only specific cookies to Streamlit.
    # The browser can still provide the token, which is verified in the database.
    read_cookie = component(
        "manasuke_session_cookie_reader",
        js="""
        export default function ({data, setStateValue}) {
            const prefix = data + '=';
            const cookie = document.cookie.split(';').map(entry => entry.trim())
                .find(entry => entry.startsWith(prefix));
            if (cookie) setStateValue('token', cookie.slice(prefix.length));
        }
        """,
    )
    result = read_cookie(
        key="manasuke_session_cookie_reader",
        data=SESSION_COOKIE,
        default={"token": None},
        on_token_change=lambda: None,
    )
    return result.token


def _render_cookie_update() -> None:
    update = st.session_state.pop(_COOKIE_UPDATE, None)
    if update is None:
        return

    token, remember = update
    # Streamlit exposes the cookies from the initial request as read-only.
    # Set the browser cookie before the next connection, using only a generated token.
    cookie_path = "/" + st.get_option("server.baseUrlPath").strip("/")
    data = json.dumps(
        {
            "name": SESSION_COOKIE,
            "token": token,
            "path": cookie_path,
            "maxAge": int(SESSION_LIFETIME.total_seconds()) if remember else 0,
        }
    ).replace("<", "\\u003c")
    st.html(
        f"""<script>
        (() => {{
            const {{name, token, path, maxAge}} = {data};
            const cookie = `${{name}}=${{token}}`;
            // Avoid deleting a newer login made in another tab.
            if (maxAge === 0 && !document.cookie.split(';').some(
                entry => entry.trim() === cookie
            )) return;
            const secure = location.protocol === 'https:' ? '; Secure' : '';
            document.cookie = cookie + `; Path=${{path}}; Max-Age=${{maxAge}}; SameSite=Strict` + secure;
        }})();
        </script>""",
        unsafe_allow_javascript=True,
    )


def _set_authenticated(participant_id: str) -> None:
    clear_chat_state()
    _clear_learning_state()
    st.session_state[SESSION_AUTHENTICATED] = True
    st.session_state[SESSION_PARTICIPANT_ID] = participant_id
    st.session_state.pop("manasuke_authenticated", None)
    st.session_state.pop("manasuke_participant_id", None)


def _clear_authentication() -> None:
    clear_chat_state()
    _clear_learning_state()
    st.session_state.pop(SESSION_AUTHENTICATED, None)
    st.session_state.pop(SESSION_PARTICIPANT_ID, None)
    st.session_state.pop("manasuke_authenticated", None)
    st.session_state.pop("manasuke_participant_id", None)
    # The initial request's cookie remains in st.context even after logout.
    # Keep an explicit empty value to prevent restoring it in this connection.
    st.session_state[_SESSION_TOKEN] = None
    st.session_state.pop(_COOKIE_UPDATE, None)


def is_authenticated() -> bool:
    # Allow an already authenticated connection created before this change.
    if (
        st.session_state.get(_SESSION_TOKEN) is None
        and st.session_state.get(SESSION_AUTHENTICATED)
        and current_participant_id()
    ):
        return True
    if _SESSION_TOKEN not in st.session_state:
        token = st.context.cookies.get(SESSION_COOKIE)
        if token is None:
            token = _read_browser_cookie()
        if token is None:
            return False
        st.session_state[_SESSION_TOKEN] = token

    token = st.session_state[_SESSION_TOKEN]
    if token is not None:
        try:
            participant_id = AccountService(get_db_path()).resolve_session(token)
        except sqlite3.Error:
            logger.exception("Account session verification failed")
            st.error("ログイン状態を確認できませんでした。時間をおいて再度お試しください。")
            st.stop()

        if participant_id is not None:
            if (
                not st.session_state.get(SESSION_AUTHENTICATED)
                or current_participant_id() != participant_id
            ):
                _set_authenticated(participant_id)
            _render_cookie_update()
            return True
        _clear_authentication()

    _render_cookie_update()
    return False


def current_participant_id() -> str | None:
    value = st.session_state.get(SESSION_PARTICIPANT_ID)
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _start_session(participant_id: str, token: str) -> None:
    _set_authenticated(participant_id)
    st.session_state[_SESSION_TOKEN] = token
    st.session_state[_COOKIE_UPDATE] = (token, True)


def authenticate(*, login_id: str, password: str) -> bool:
    token = AccountService(get_db_path()).authenticate_and_create_session(login_id, password)
    if token is None:
        return False
    _start_session(login_id.strip(), token)
    return True


def register_account(*, login_id: str, password: str) -> str:
    normalized_id, token = AccountService(get_db_path()).create_account_and_session(login_id, password)
    _start_session(normalized_id, token)
    return normalized_id


def logout() -> None:
    token = st.session_state.get(_SESSION_TOKEN)
    AccountService(get_db_path()).revoke_session(token)
    _clear_authentication()
    if token is not None:
        st.session_state[_COOKIE_UPDATE] = (token, False)


def _clear_learning_state() -> None:
    for key in list(st.session_state):
        if key.startswith(("learning-draft:", "plan-setup-", "plan-review-", "plan-page-request-",
                           "manasuke_learning_settings_section_", "manasuke-content-drafts-")):
            del st.session_state[key]


def clear_chat_state() -> None:
    for key in list(st.session_state.keys()):
        if str(key).startswith("manasuke_chat_"):
            del st.session_state[key]


def require_participant() -> str:
    if not is_authenticated():
        st.error("このページを利用するには、最初にログインしてください。")
        st.page_link("app.py", label="ログイン画面へ")
        st.stop()

    participant_id = current_participant_id()
    if participant_id is None:
        logout()
        st.error("参加者情報を確認できませんでした。")
        st.stop()

    if not ParticipantRepository(get_db_path()).exists(participant_id):
        logout()
        st.error("この参加者IDは現在利用できません。")
        st.stop()

    return participant_id
