from __future__ import annotations

import logging
import sqlite3

import streamlit as st

from domain.time_rules import now_jst
from ui.chat import render_chat
from ui.dashboard import render_dashboard
from ui.navigation import HOME_PAGE, has_unsaved_learning_changes, render_navigation
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import (
    authenticate,
    is_authenticated,
    logout,
    register_account,
    require_participant,
)

st.set_page_config(
    page_title="Manasuke",
    page_icon=APP_ICON_PATH,
    layout="wide",
    initial_sidebar_state="collapsed",
)

if is_authenticated():
    participant_id = require_participant()
    render_navigation("ホーム")
    render_chat(
        participant_id=participant_id,
        db_path=get_db_path(),
        current_page=HOME_PAGE,
    )
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", gap="small"):
        st.title(HOME_PAGE, width="content")
        logout_label = "ログアウト（未保存の変更を破棄）" if has_unsaved_learning_changes() else "ログアウト"
        signing_out = st.button(logout_label, key="home-logout", type="tertiary", icon=":material/logout:")
    if signing_out:
        try:
            logout()
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Account logout failed")
            st.error("ログアウトに失敗しました。時間をおいて再度お試しください。")
        else:
            st.rerun()
    render_dashboard(
        participant_id=participant_id,
        db_path=get_db_path(),
        now=now_jst(),
    )

else:
    st.title("Manasuke")
    st.write("快適な勉強ライフをサポートする学習管理アプリ")

    form_columns = st.columns([1, 2, 1])
    with form_columns[1]:
        login_tab, register_tab = st.tabs(("ログイン", "新規登録"))

        with login_tab:
            st.caption("すでにアカウントをお持ちの方")
            with st.form("participant-login"):
                login_id = st.text_input(
                    "ログインID",
                    max_chars=32,
                    key="login_id",
                )
                password = st.text_input(
                    "パスワード",
                    type="password",
                    max_chars=128,
                    key="login_password",
                )
                login_submitted = st.form_submit_button(
                    "ログイン",
                    type="primary",
                    width="stretch",
                )

            if login_submitted:
                try:
                    success = authenticate(
                        login_id=login_id,
                        password=password,
                    )
                except sqlite3.Error:
                    logging.getLogger(__name__).warning("Account authentication database unavailable")
                    st.error("一時的にログインできません。時間をおいて再度ログインしてください。")
                else:
                    if success:
                        st.rerun()
                    else:
                        st.error("ログインIDまたはパスワードを確認してください。入力内容を確認して、もう一度お試しください。")

        with register_tab:
            st.caption("新しく利用を始める方")
            with st.form("account-registration"):
                new_login_id = st.text_input(
                    "ログインID",
                    max_chars=32,
                    help="英数字で始まる3〜32文字。英数字、ピリオド、ハイフン、アンダースコアが使えます。",
                    key="register_login_id",
                )
                new_password = st.text_input(
                    "パスワード（12文字以上）",
                    type="password",
                    max_chars=128,
                    key="register_password",
                )
                confirm_password = st.text_input(
                    "パスワード（確認）",
                    type="password",
                    max_chars=128,
                    key="register_password_confirmation",
                )
                register_submitted = st.form_submit_button(
                    "アカウントを作成してログイン",
                    type="primary",
                    width="stretch",
                )

            if register_submitted:
                if new_password != confirm_password:
                    st.error("確認用パスワードが一致しません。")
                else:
                    try:
                        register_account(
                            login_id=new_login_id,
                            password=new_password,
                        )
                    except ValueError as exc:
                        st.error(str(exc))
                    except sqlite3.Error:
                        logging.getLogger(__name__).warning("Account registration database unavailable")
                        st.error(
                            "一時的にアカウントを作成できません。時間をおいて再度お試しください。"
                        )
                    else:
                        st.rerun()
