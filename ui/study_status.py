from collections import Counter
from collections.abc import Sequence

import streamlit as st

from domain.enums import StudyResultStatus

RESULT_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}


def render_study_statuses(statuses: Sequence[StudyResultStatus | None]) -> None:
    counts = Counter(statuses)
    for status, label in RESULT_LABELS.items():
        count = counts[status]
        if not count:
            continue
        if count < len(statuses):
            label += f" {count}件"
        if status == StudyResultStatus.COMPLETED:
            st.badge(label, icon=":material/check:", color="green")
        else:
            st.badge(label, color="blue" if status == StudyResultStatus.PARTIAL else "gray")
