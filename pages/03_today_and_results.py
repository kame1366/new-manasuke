from __future__ import annotations

import logging
import sqlite3

import streamlit as st

from domain.enums import StudyResultStatus
from domain.time_rules import now_jst, to_jst
from repositories.mana_motivation_repository import ManaMotivationRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.reflection_memory import ReflectionMemory
from ui.chat import render_chat
from ui.chat_motivation import render_reaction
from ui.formatters import format_datetime, format_plan_item_work
from ui.navigation import RECORDS_PAGE, render_navigation
from ui.reflection_memory import render_management
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import require_participant

logger = logging.getLogger(__name__)

st.set_page_config(
    page_title="過去の記録 | Manasuke",
    page_icon=APP_ICON_PATH,
    layout="wide",
    initial_sidebar_state="collapsed",
)

participant_id = require_participant()
render_navigation("過去の記録")
db_path = get_db_path()
render_chat(participant_id=participant_id, db_path=db_path, current_page=RECORDS_PAGE)
result_repository = StudyResultRepository(db_path)
target_repository = StudyTargetRepository(db_path)

st.title("過去の記録")
with st.expander("振り返りと勉強の工夫"):
    render_management(ReflectionMemory(db_path, participant_id), f"manasuke_chat_{participant_id}_records_memory")

try:
    targets = {
        target.id: target
        for target in target_repository.list_by_participant(participant_id)
    }
    recorded_items = result_repository.list_recorded_items(participant_id=participant_id)
except Exception:
    logger.exception("Failed to load study result history")
    st.error("過去の記録を読み込めませんでした。")
    st.stop()

status_labels = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}


def _item_sort_key(item):
    local_date = (
        item.study_date
        if item.study_date is not None
        else to_jst(item.start_at).date()
    )
    if item.study_date is not None:
        return (local_date, 1, item.sequence_in_day, item.id)
    return (local_date, 0, item.start_at, item.id)


try:
    unlocked = ManaMotivationRepository(db_path).reactions(participant_id, now_jst().date())
except (sqlite3.Error, ValueError):
    logger.exception("Could not load Mana stamps")
else:
    if unlocked:
        with st.expander("解除した実績"):
            for reaction in unlocked:
                render_reaction(reaction)

st.divider()
if not recorded_items:
    st.info("まだ記録はありません。")
else:
    recorded_items.sort(
        key=lambda pair: _item_sort_key(pair[0]),
        reverse=True,
    )
    for item, result in recorded_items:
        target = targets.get(item.study_target_id)
        if target is None:
            continue
        with st.container(border=True):
            st.write(
                f"**{item.study_date.isoformat() if item.study_date else format_datetime(item.start_at)}**　"
                f"{format_plan_item_work(item=item, target=target)}"
            )
            details = [status_labels[result.status]]
            if result.actual_end_position is not None:
                details.append(f"p.{result.actual_end_position}まで")
            if result.actual_minutes is not None:
                details.append(f"実績{result.actual_minutes}分")
            st.caption("｜".join(details))
