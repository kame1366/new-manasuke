from __future__ import annotations

import streamlit as st

from domain.study_cadence import StudyCadence, StudyFrequency, StudyPattern
from ui.navigation import open_plan

CONFLICT_MESSAGE = "他の操作で情報が変更されました。最新の内容を開き直してください。"
DRAFT_NOTICE = "未保存の変更があります。"

PATTERN_LABELS = {
    StudyPattern.FINISH: "終わるまで取り組む",
    StudyPattern.REPEAT: "繰り返し取り組む",
}
FREQUENCY_LABELS = {
    StudyFrequency.DAILY: "毎日",
    StudyFrequency.WEEKLY: "週に何回か",
    StudyFrequency.WEEKDAYS: "曜日を指定する",
    StudyFrequency.FLEXIBLE: "計画に合わせておまかせ",
}
WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")


def render_cadence(prefix: str, current: StudyCadence | None, *, show_errors: bool = False,
                   ranged: bool = False) -> StudyCadence | None:
    labels = tuple(PATTERN_LABELS)
    pattern = current.pattern if current and current.pattern in labels else None
    if ranged:
        repeat = st.checkbox(
            "繰り返し取り組む", value=pattern == StudyPattern.REPEAT,
            key=f"{prefix}repeat-range", persist_state="session",
        )
        pattern = StudyPattern.REPEAT if repeat else StudyPattern.FINISH
    else:
        pattern = st.radio(
            "どのように取り組みますか？", labels,
            index=labels.index(pattern) if pattern is not None else None,
            format_func=PATTERN_LABELS.__getitem__, captions=["例 テスト直し・レポート作成", "例 予習・リスニング"],
            key=f"{prefix}pattern", persist_state="session",
        )
    if pattern is None:
        if show_errors:
            st.error("取り組み方を選んでください。")
        return None
    if pattern == StudyPattern.FINISH:
        if ranged:
            return StudyCadence(pattern)
        divided = st.checkbox("何回かに分けて取り組む", value=bool(current and current.pattern == pattern and current.count),
                              key=f"{prefix}divide", persist_state="session")
        count = st.number_input(
            "回数の目安（任意）", min_value=2, max_value=99, step=1,
            value=current.count if current and current.pattern == pattern else None,
            key=f"{prefix}finish-count", persist_state="session",
        ) if divided else None
        return StudyCadence(pattern, count=count)

    options = tuple(FREQUENCY_LABELS)
    frequency = current.frequency if current else None
    frequency = st.selectbox("頻度", options, index=options.index(frequency) if frequency else None,
                             format_func=FREQUENCY_LABELS.__getitem__, key=f"{prefix}frequency", persist_state="session")
    if frequency is None:
        if show_errors:
            st.error("頻度を選んでください。")
        return None
    count = None
    weekdays = ()
    if frequency == StudyFrequency.WEEKLY:
        count = st.number_input("1週間の回数", min_value=1, max_value=7, step=1,
                                value=current.count if current and current.frequency == frequency else None,
                                key=f"{prefix}weekly-count", persist_state="session")
        if count is None:
            if show_errors:
                st.error("1週間の回数を入力してください。")
            return None
    elif frequency == StudyFrequency.WEEKDAYS:
        weekdays = tuple(sorted(st.multiselect(
            "取り組む曜日", tuple(range(7)), format_func=WEEKDAYS.__getitem__,
            default=list(current.weekdays) if current else [], key=f"{prefix}weekdays", persist_state="session",
        )))
        if not weekdays:
            if show_errors:
                st.error("取り組む曜日を選んでください。")
            return None
    return StudyCadence(pattern, frequency, count, weekdays)


def editor_prefix(participant_id: str, editor: str) -> str:
    return f"learning-draft:{participant_id}:{editor}:"


def mark_draft(prefix: str, dirty: bool) -> None:
    st.session_state[f"{prefix}dirty"] = dirty
    if dirty:
        st.html("<span data-manasuke-unsaved hidden></span>")


def close_editor(prefix: str) -> None:
    for key in list(st.session_state):
        if key.startswith(prefix):
            del st.session_state[key]


def save_actions(
    *,
    key: str,
    can_review: bool,
    save_label: str = "変更を保存",
    only_label: str = "設定だけ保存する",
    review_label: str = "保存して計画を作り直す",
    cancel_label: str = "キャンセル（変更を破棄）",
) -> str | None:
    with st.container(horizontal=True, wrap=True, gap="small"):
        if can_review:
            if st.button(review_label, key=f"{key}review", type="primary"):
                return "review"
            save_label = only_label
        if st.button(
            save_label, key=f"{key}save", type="secondary" if can_review else "primary"
        ):
            return "save"
        if st.button(cancel_label, key=f"{key}cancel", type="tertiary"):
            return "cancel"
    return None


def finish_save(
    participant_id: str,
    prefix: str,
    *,
    action: str,
    current_page: str,
    message: str,
) -> None:
    close_editor(prefix)
    if action != "cancel":
        st.session_state[f"learning-flash-{participant_id}"] = message
    if action == "review":
        open_plan(participant_id, current_page=current_page, review=True)
    st.rerun()
