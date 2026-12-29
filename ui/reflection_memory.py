from __future__ import annotations

import json
import re
import sqlite3

import streamlit as st

from domain.time_rules import now_jst
from services.reflection_memory import ReflectionMemory

PURPOSE = "振り返りで話した勉強の工夫を、次の相談や計画作成に活かせるよ。保存した内容はいつでも確認・削除できるよ。"


def requested_management(text: str) -> bool:
    text = text.strip().removesuffix("。")
    return bool(re.search(r"(?:勉強方法|勉強の工夫|振り返り|(?:この|その|の)気づき|覚えていること|覚えたこと)"
                          r".{0,28}(?:覚えて|覚えた|保存|見せ|一覧|違う|修正|訂正|消し|削除|忘れ)|"
                          r"^(?:これ|それ)(?:を)?忘れて(?:ね|ください)?$", text))


def _change(repository: ReflectionMemory, enable: bool, revision: int) -> None:
    if not repository.set_preference(enable, expected=revision):
        st.toast("保存設定が変わりました。もう一度選んでください。")
    st.rerun()


def offer_consent(repository: ReflectionMemory, key: str) -> None:
    try:
        _, revision = repository.preference()
        if revision:
            return
        with st.expander("勉強の工夫を覚える"):
            st.caption(PURPOSE)
            with st.container(horizontal=True, gap="small"):
                if st.button("保存する", key=f"{key}-enable"):
                    _change(repository, True, revision)
                if st.button("今はしない", key=f"{key}-decline", type="tertiary"):
                    _change(repository, False, revision)
    except sqlite3.Error:
        st.caption("保存設定を確認できませんでした。")


def render_management(repository: ReflectionMemory, key: str, *, compact: bool = False) -> None:
    try:
        _manage(repository, key, compact)
    except sqlite3.Error:
        st.warning("振り返りの保存内容を確認できませんでした。")


def _manage(repository: ReflectionMemory, key: str, compact: bool) -> None:
    enabled, revision = repository.preference()
    page = st.session_state.get(f"{key}-page", 0)
    summaries, insights = repository.list_saved(offset=page * 20)
    if not compact:
        st.caption("学習実績とは別に保存されます。削除するまで残り、停止中は相談・計画に使われません。")
        if enabled:
            if st.button("保存と活用を停止", key=f"{key}-stop"):
                _change(repository, False, revision)
        else:
            st.caption(PURPOSE if not revision else "再開すると、残っている気づきも相談・計画に使います。")
            if st.button("保存と活用を再開" if revision else "保存を許可", key=f"{key}-start"):
                _change(repository, True, revision)
    if not (summaries or insights):
        st.caption("このページに保存内容はありません。" if page else "保存された振り返りはありません。")
    for label, entries in (("勉強の工夫", insights), ("振り返りの履歴", summaries)):
        if not entries:
            continue
        st.markdown(f"**{label}**")
        selected = st.selectbox(
            f"{label}を選ぶ", (None, *entries), key=f"{key}-{label}-selected",
            format_func=lambda entry: "選択してください" if entry is None else
                         f"{entry.study_day} {entry.title or ''} {entry.content[:55]}",
        )
        if selected is None:
            continue
        item_key = f"{key}-{label}-{selected.key}-{selected.version}"
        with st.expander("確認・修正・削除"):
            updated = st.text_area("保存した内容", value=selected.content, max_chars=160, key=item_key)
            if st.button("修正を保存", key=f"{item_key}-edit", disabled=updated.strip() == selected.content):
                if repository.edit(selected, updated, now_jst()):
                    st.rerun()
                st.warning("修正できませんでした。内容や最新の版を確認してください。")
            st.caption("関連する勉強の工夫も削除します。" if isinstance(selected.key, str) else
                       "元の振り返りからも、この工夫を取り除きます。")
            if st.checkbox("この内容を削除する", key=f"{item_key}-delete-check") and st.button(
                "削除を確定", key=f"{item_key}-delete",
            ):
                if repository.delete(selected):
                    st.rerun()
                st.warning("内容が変わりました。選び直してください。")
    with st.container(horizontal=True, gap="small"):
        if page and st.button("前へ", key=f"{key}-prev"):
            st.session_state[f"{key}-page"] = page - 1
            st.rerun()
        if max(len(summaries), len(insights)) == 20 and st.button("次へ", key=f"{key}-next"):
            st.session_state[f"{key}-page"] = page + 1
            st.rerun()
    if not compact and (summaries or insights or page):
        if st.button("保存内容をエクスポート", key=f"{key}-prepare-export"):
            data = repository.export()
            st.download_button("JSONをダウンロード", json.dumps(data, ensure_ascii=False, indent=2),
                               "manasuke-reflections.json", mime="application/json", key=f"{key}-download")
        with st.expander("保存内容をすべて削除"):
            summary_count, insight_count = repository.counts()
            label = f"振り返り{summary_count}件と勉強の工夫{insight_count}件を削除する"
            if st.checkbox(label, key=f"{key}-all-check-{revision}") and st.button(
                "すべて削除する", key=f"{key}-delete-all"
            ):
                if repository.delete_all(revision, (summary_count, insight_count)):
                    st.session_state[f"{key}-page"] = 0
                    st.rerun()
                st.warning("保存内容が変わりました。読み直してから確認してください。")
