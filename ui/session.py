from __future__ import annotations

import streamlit as st

from repositories.participant_repository import (
    ParticipantRepository,
)
from services.account_service import AccountService
from ui.runtime import get_db_path

SESSION_AUTHENTICATED = (
    "manasuke_account_authenticated"
)

SESSION_PARTICIPANT_ID = (
    "manasuke_login_id"
)


def is_authenticated() -> bool:
    return bool(
        st.session_state.get(
            SESSION_AUTHENTICATED,
            False,
        )
    )


def current_participant_id() -> str | None:
    value = st.session_state.get(
        SESSION_PARTICIPANT_ID
    )

    if not isinstance(
        value,
        str,
    ):
        return None

    value = value.strip()

    return value or None


def authenticate(
    *,
    login_id: str,
    password: str,
) -> bool:
    if not AccountService(get_db_path()).authenticate(login_id, password):
        return False

    clear_chat_state()
    st.session_state[
        SESSION_AUTHENTICATED
    ] = True

    st.session_state[
        SESSION_PARTICIPANT_ID
    ] = login_id.strip()

    st.session_state.pop("manasuke_authenticated", None)
    st.session_state.pop("manasuke_participant_id", None)

    return True


def register_account(
    *,
    login_id: str,
    password: str,
) -> str:
    normalized_id = AccountService(get_db_path()).create_account(
        login_id,
        password,
    )
    clear_chat_state()
    st.session_state[SESSION_AUTHENTICATED] = True
    st.session_state[SESSION_PARTICIPANT_ID] = normalized_id
    st.session_state.pop("manasuke_authenticated", None)
    st.session_state.pop("manasuke_participant_id", None)
    return normalized_id


def logout() -> None:
    clear_chat_state()
    st.session_state.pop(
        SESSION_AUTHENTICATED,
        None,
    )

    st.session_state.pop(
        SESSION_PARTICIPANT_ID,
        None,
    )
    st.session_state.pop("manasuke_authenticated", None)
    st.session_state.pop("manasuke_participant_id", None)


def clear_chat_state() -> None:
    for key in list(st.session_state.keys()):
        if str(key).startswith("manasuke_chat_"):
            del st.session_state[key]


def require_participant() -> str:
    if not is_authenticated():
        st.error(
            "このページを利用するには、"
            "最初に参加者IDでログインしてください。"
        )

        st.page_link(
            "app.py",
            label="ログイン画面へ",
        )

        st.stop()

    participant_id = (
        current_participant_id()
    )

    if participant_id is None:
        logout()

        st.error(
            "参加者情報を確認できませんでした。"
        )

        st.stop()

    repository = (
        ParticipantRepository(
            get_db_path()
        )
    )

    if not repository.exists(
        participant_id
    ):
        logout()

        st.error(
            "この参加者IDは現在利用できません。"
        )

        st.stop()

    return participant_id