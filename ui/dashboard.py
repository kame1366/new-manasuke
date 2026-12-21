from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime
from pathlib import Path

import streamlit as st

from domain.enums import AttemptStage, PlanningTimeMode, StudyResultStatus
from domain.models import PlanItem
from domain.time_rules import to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from ui.formatters import (
    format_datetime,
    format_plan_item_work,
    format_plan_items_work,
    format_time,
    group_adjacent_plan_items,
)
from ui.navigation import PAGE_TARGETS, open_settings
from ui.plan_coverage import visible_plan_items
from ui.readiness import has_available_time, visible_attempt, visible_today_items

logger = logging.getLogger(__name__)

RESULT_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}


def _navigate_to_settings(section: str, participant_id: str) -> None:
    open_settings(participant_id, section)


def _navigate_to_page(page: str) -> None:
    st.switch_page(page)


def _setup_step(
    *,
    number: int,
    title: str,
    status: str,
    section: str,
    action: str,
    participant_id: str,
) -> None:
    with st.container(border=True):
        st.markdown(f"**STEP {number}｜{title}**")
        st.caption(status)
        clicked = st.button(
            action,
            key=f"dashboard-setup-{section}",
            type=(
                "primary"
                if section == "plan" or status.startswith("未設定")
                else "secondary"
            ),
            width="stretch",
        )
        if clicked:
            if section == "plan":
                _navigate_to_page(PAGE_TARGETS["学習計画"])
            else:
                _navigate_to_settings(section, participant_id)


def render_dashboard(
    *,
    participant_id: str,
    db_path: str | Path,
    now: datetime,
) -> None:
    targets_repository = StudyTargetRepository(db_path)
    availability_repository = AvailabilityRepository(db_path)
    plans_repository = PlanRepository(db_path)
    results_repository = StudyResultRepository(db_path)

    try:
        targets = targets_repository.list_active_by_participant(
            participant_id
        )
        weekly_times = availability_repository.list_available_times(
            participant_id
        )
        extra_times = availability_repository.list_extra_available_times(
            participant_id
        )
        time_settings = ParticipantRepository(db_path).get_time_settings(participant_id)
        status = PlanVersionStatusService(db_path).get_status(
            participant_id=participant_id,
            now=now,
        )
        active_attempt = visible_attempt(
            PlanGenerationApplicationService(db_path=db_path).get_active_attempt(participant_id=participant_id),
            now=now,
        )
        plan = status.active_plan or status.next_plan
        show_setup = not targets or (
            plan is None and not plans_repository.list_by_participant(participant_id)
        )
    except Exception:
        logger.exception("Failed to load dashboard data")
        st.error("ホーム画面の情報を読み込めませんでした。時間をおいて再度お試しください。")
        return

    availability_ready = has_available_time(
        weekly_times,
        extra_times,
        now=now,
    )
    st.title("ホーム")
    weekday_labels = ("月", "火", "水", "木", "金", "土", "日")
    local_today = to_jst(now)
    st.write(
        local_today.strftime("%Y年%m月%d日")
        + f"（{weekday_labels[local_today.weekday()]}）"
    )

    if active_attempt is not None:
        if active_attempt.stage == AttemptStage.AWAITING_GOAL_DECISION:
            st.warning("学習目標の期限条件を選ぶ必要があります。選択画面から計画作成を続けてください。")
            st.button(
                "目標の期限条件を選ぶ",
                key="dashboard-resume-goal-decision",
                on_click=_navigate_to_page,
                args=(PAGE_TARGETS["学習計画"],),
                type="primary",
            )
        else:
            stage_labels = {
                AttemptStage.FEASIBILITY: "学習条件を確認しています。",
                AttemptStage.AI_PLANNING: "学習内容の配分を考えています。",
                AttemptStage.SCHEDULING: "学習する日時を調整しています。",
            }
            st.info(
                stage_labels.get(
                    active_attempt.stage,
                    "学習計画を作成しています。",
                )
            )

    if show_setup:
        st.subheader("学習を始める準備")
        targets_column, plan_column = st.columns(2)
        with targets_column:
            _setup_step(
                number=1,
                title="学習タスク",
                status="設定済み" if targets else "未設定・確認が必要です",
                section="targets",
                action="学習タスクを確認する",
                participant_id=participant_id,
            )
        with plan_column:
            _setup_step(
                number=2,
                title="学習計画",
                status=(
                    "学習タスクを設定したあとに計画を見直せます"
                    if plan is not None
                    else "まだ計画はありません"
                ),
                section="plan",
                action="学習計画を確認する" if plan is not None else "学習計画を作成する",
                participant_id=participant_id,
            )
        return

    if time_settings is not None and time_settings.mode == PlanningTimeMode.DETAILED and not availability_ready:
        st.info("学習できる時間がまだ登録されていません。曜日ごとの時間、または日付指定の時間を設定できます。")
        if st.button(
            "学習できる時間を設定する",
            key="dashboard-missing-time",
        ):
            _navigate_to_settings("time", participant_id)

    if plan is None:
        st.info("有効な学習計画はありません。設定を確認して、学習計画を作成しましょう。")
        st.button(
            "学習計画を作成する",
            key="dashboard-no-plan",
            on_click=_navigate_to_page,
            args=(PAGE_TARGETS["学習計画"],),
            type="primary",
        )
        return

    if status.next_plan is not None:
        st.info(
            "次の学習計画は"
            f"{format_datetime(status.next_plan.effective_from)}から利用できます。"
        )

    try:
        conflicts = PlanVersionStatusService(db_path).list_time_conflicts(
            participant_id=participant_id, now=now, status=status,
        )
    except Exception:
        logger.exception("Failed to inspect current time settings")
        conflicts = {}
        st.warning("現在の時間設定と計画を照合できませんでした。")
    if conflicts:
        st.warning(f"現在の時間設定では実行できない予定が{sum(map(len, conflicts.values()))}件あります。")
        st.button("学習計画を確認する", key="dashboard-time-conflicts",
                  on_click=_navigate_to_page, args=(PAGE_TARGETS["学習計画"],))
    elif any(p.source_planning_data_version != status.current_version
             for p in (status.active_plan, *status.future_plans) if p is not None):
        st.warning("学習設定が変更されています。必要に応じて再計画してください。")

    active_plan = status.active_plan
    today_items: list[PlanItem] = []
    if active_plan is not None:
        try:
            plan_items = plans_repository.list_items(
                participant_id=participant_id,
                plan_id=active_plan.id,
            )
            today_items = visible_today_items(visible_plan_items(active_plan, plan_items), targets, now=now)
            plan_results = results_repository.list_plan_results(
                participant_id=participant_id, plan_id=active_plan.id
            )
            today_results = {item.id: plan_results.get(item.id) for item in today_items}
        except Exception:
            logger.exception("Failed to load today's plan items")
            st.error("今日の学習予定を読み込めませんでした。")
            return
    else:
        today_results = {}

    counts = Counter(
        result.status if result is not None else None
        for result in today_results.values()
    )
    total = len(today_items)
    completed = counts[StudyResultStatus.COMPLETED]
    detailed = active_plan is None or active_plan.time_mode == PlanningTimeMode.DETAILED
    percentage = round(completed * 100 / total) if total else None

    st.subheader("今日の予定")
    metric_columns = st.columns(3 if detailed else 2)
    metric_columns[0].metric("予定", f"{total}件")
    if detailed:
        metric_columns[1].metric("予定時間", f"{sum(item.planned_minutes for item in today_items)}分")
    metric_columns[-1].metric(
        "今日の達成率", f"{percentage}%" if percentage is not None else "—"
    )
    if percentage is None:
        st.info("今日の学習予定はありません。")
        return

    st.progress(
        percentage,
        text=(
            f"完了 {completed}/{total}件 · "
            f"途中まで {counts[StudyResultStatus.PARTIAL]}件 · "
            f"未着手 {counts[StudyResultStatus.NOT_DONE]}件 · 未記録 {counts[None]}件"
        ),
    )
    targets_by_id = {target.id: target for target in targets}
    for group in group_adjacent_plan_items(today_items):
        first, last = group[0], group[-1]
        target = targets_by_id[first.study_target_id]
        labels = [
            RESULT_LABELS[result.status] if (result := today_results[item.id]) else "未記録"
            for item in group
        ]
        with st.container(border=True):
            time_prefix = (
                f"{format_time(first.start_at)}〜{format_time(last.end_at)}｜"
                if detailed and first.start_at is not None else ""
            )
            st.markdown(f"**{time_prefix}{target.title}**")
            work = format_plan_items_work(items=group, target=target)
            details = [work] if work != target.title else []
            if detailed:
                details.append(f"予定 {sum(item.planned_minutes for item in group)}分")
            if len(group) == 1:
                details.append(labels[0])
            else:
                details.append(f"{len(group)}件の予定")
                details.extend(f"{label} {count}件" for label, count in Counter(labels).items())
            st.caption(" · ".join(details))
            if len(group) > 1:
                with st.expander("予定の内訳"):
                    for item, label in zip(group, labels):
                        prefix = (
                            f"{format_time(item.start_at)}〜{format_time(item.end_at)}｜"
                            if detailed and item.start_at is not None else ""
                        )
                        minutes = f" · {item.planned_minutes}分" if detailed else ""
                        st.write(f"{prefix}{format_plan_item_work(item=item, target=target)}{minutes} · {label}")
