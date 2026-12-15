from __future__ import annotations

import logging

import streamlit as st

from domain.enums import PlanningTimeMode, StudyResultStatus
from domain.time_rules import now_jst, to_jst
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_version_status_service import PlanVersionStatusService
from ui.chat import render_chat, select_chat_task
from ui.formatters import format_datetime, format_plan_item_work
from ui.navigation import render_navigation
from ui.runtime import get_db_path
from ui.session import require_participant

logger = logging.getLogger(__name__)

st.set_page_config(
    page_title="学習記録 | Manasuke",
    page_icon="✅",
    layout="wide",
    initial_sidebar_state="auto",
)

render_navigation("学習記録")

participant_id = require_participant()
db_path = get_db_path()
now = now_jst()
render_chat(participant_id=participant_id, db_path=db_path)
plan_repository = PlanRepository(db_path)
result_repository = StudyResultRepository(db_path)
target_repository = StudyTargetRepository(db_path)

st.title("学習記録")
st.caption("保存済みの学習実績を確認できます。新しい記録や訂正はManasuke君のチャットから行えます。")

try:
    targets = {
        target.id: target
        for target in target_repository.list_by_participant(participant_id)
    }
    plan_status = PlanVersionStatusService(db_path).get_status(
        participant_id=participant_id,
        now=now,
    )
    active_plan = plan_status.active_plan
    today_items = (
        plan_repository.list_items(
            participant_id=participant_id,
            plan_id=active_plan.id,
        )
        if active_plan is not None
        else []
    )
    recorded_items = []
    for plan in plan_repository.list_by_participant(participant_id):
        for item in plan_repository.list_items(
            participant_id=participant_id,
            plan_id=plan.id,
        ):
            result = result_repository.get_by_plan_item(
                participant_id=participant_id,
                plan_item_id=item.id,
            )
            if result is not None:
                recorded_items.append((item, result))
except Exception:
    logger.exception("Failed to load study result history")
    st.error("学習記録を読み込めませんでした。")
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

st.subheader("今日のタスク")
unrecorded_today = []
for item in sorted(
    today_items,
    key=lambda value: (
        value.sequence_in_day
        if value.sequence_in_day is not None
        else value.start_at,
        value.id,
    ),
):
    item_date = (
        item.study_date
        if item.study_date is not None
        else to_jst(item.start_at).date()
    )
    if item.is_cancelled or item_date != now.date():
        continue
    target = targets.get(item.study_target_id)
    if target is None:
        continue
    result = result_repository.get_by_plan_item(
        participant_id=participant_id,
        plan_item_id=item.id,
    )
    if result is not None:
        continue
    unrecorded_today.append(item)
    with st.container(border=True):
        st.write(format_plan_item_work(item=item, target=target))
        if active_plan.time_mode == PlanningTimeMode.DETAILED:
            st.caption(
                f"{format_datetime(item.start_at)}　・予定 {item.planned_minutes}分"
            )
        if st.button(
            "Manasuke君で記録する",
            key=f"record-in-chat-{item.id}",
        ):
            select_chat_task(participant_id, item.id)

if not unrecorded_today:
    st.info("今日の未記録タスクはありません。")

st.divider()
st.subheader("保存済みの実績")
if not recorded_items:
    st.info("まだ学習実績はありません。")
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
