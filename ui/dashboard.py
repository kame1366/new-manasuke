from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import streamlit as st

from domain.enums import AttemptStage, PlanningTimeMode, StudyResultStatus
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.time_rules import to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.mana_motivation_repository import ManaMotivationRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from ui.chat import open_chat_reflection, open_chat_report, open_chat_support
from ui.formatters import (
    format_datetime,
    format_plan_item_work,
    format_plan_items_work,
    format_time,
    group_adjacent_plan_items,
)
from ui.navigation import HOME_PAGE, PAGE_TARGETS, PLAN_PAGE, open_plan, open_settings
from ui.plan_coverage import visible_plan_items
from ui.readiness import (
    REVIEW_CHANGED_PLAN,
    UNREFLECTED_CHANGES,
    has_available_time,
    visible_attempt,
    visible_today_items,
)
from ui.study_status import RESULT_LABELS, render_study_statuses

logger = logging.getLogger(__name__)


def _dismiss_week(repository: ManaMotivationRepository, participant_id: str, week: date) -> None:
    try:
        repository.acknowledge_week(participant_id, week)
    except sqlite3.Error:
        logger.exception("Could not dismiss the weekly report")
        st.toast("案内を閉じられませんでした。もう一度お試しください。")


def _render_weekly_report(db_path: str | Path, participant_id: str, today: date) -> None:
    repository = ManaMotivationRepository(db_path)
    try:
        week = repository.offered_week(participant_id, today)
    except (sqlite3.Error, ValueError):
        logger.exception("Could not check the weekly report invitation")
        week = None
    if week is None:
        return
    with st.container(border=True, horizontal=True, vertical_alignment="center", gap="small"):
        st.button("先週のレポートを見る", key="dashboard-mana-report", on_click=open_chat_report,
                  args=(participant_id, week))
        st.button("閉じる", key="dashboard-dismiss-mana-report", type="tertiary",
                  on_click=_dismiss_week, args=(repository, participant_id, week))


def _section_heading(title: str, participant_id: str) -> None:
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", gap="small"):
        st.subheader(title, width="content")
        with st.container(horizontal=True, horizontal_alignment="right", gap="small", width="content"):
            st.button("今日を振り返る", key="dashboard-reflection", on_click=open_chat_reflection,
                      args=(participant_id,))
            st.button("マナに相談する", key="dashboard-mana-support", on_click=open_chat_support,
                      args=(participant_id,))


def _plan_progress(stage: AttemptStage, participant_id: str) -> None:
    if stage == AttemptStage.AWAITING_GOAL_DECISION:
        if st.button("期限の条件を確認する", key="dashboard-resume-goal-decision", type="primary"):
            open_plan(participant_id, current_page=HOME_PAGE)
    else:
        st.info("学習計画を作成しています。")
        if st.button("学習計画を開く", key="dashboard-plan-progress"):
            open_plan(participant_id, current_page=HOME_PAGE)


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
        has_prior_plan = bool(status.latest_saved_id or plans_repository.list_by_participant(participant_id))
        active_attempt = visible_attempt(
            PlanGenerationApplicationService(db_path=db_path).get_active_attempt(participant_id=participant_id),
            now=now,
        )
    except Exception:
        logger.exception("Failed to load dashboard data")
        st.error("ホーム画面の情報を読み込めませんでした。時間をおいて再度お試しください。")
        return

    missing_time = (
        time_settings is not None and time_settings.mode == PlanningTimeMode.DETAILED
        and not has_available_time(weekly_times, extra_times, now=now)
    )
    weekday_labels = ("月", "火", "水", "木", "金", "土", "日")
    local_today = to_jst(now)
    st.write(
        local_today.strftime("%Y年%m月%d日")
        + f"（{weekday_labels[local_today.weekday()]}）"
    )
    active_plan = status.active_plan
    stage = active_attempt.stage if active_attempt is not None else None
    if active_plan is None and status.next_plan is None:
        _section_heading("学習計画", participant_id)
        if stage is not None:
            _plan_progress(stage, participant_id)
        else:
            if not has_prior_plan:
                st.caption("最初の学習計画を作りましょう")
            if st.button("学習計画を作る", key="dashboard-setup-plan", type="primary"):
                if not targets:
                    open_settings(participant_id, "targets", current_page=HOME_PAGE, setup=True)
                if time_settings is None or time_settings.mode is None or missing_time:
                    open_settings(participant_id, "time", current_page=HOME_PAGE, setup=True)
                open_plan(participant_id, current_page=HOME_PAGE)
        _render_weekly_report(db_path, participant_id, local_today.date())
        return

    _section_heading("今日の予定", participant_id)
    if stage is not None:
        _plan_progress(stage, participant_id)
    if status.next_plan is not None:
        st.caption(f"次の学習計画は {format_datetime(status.next_plan.effective_from)} から適用されます。")
    if status.unreflected_changes:
        st.warning(UNREFLECTED_CHANGES)
        if stage is None and st.button(REVIEW_CHANGED_PLAN, key="dashboard-review-plan", type="primary"):
            open_plan(participant_id, current_page=HOME_PAGE, review=True)
    if status.active_has_changes:
        st.caption("今日の予定は変更前の計画です。")
    if active_plan is None:
        if not status.unreflected_changes and stage is None and st.button("適用予定の学習計画を見る", key="dashboard-future-plan"):
            open_plan(participant_id, current_page=HOME_PAGE)
        _render_weekly_report(db_path, participant_id, local_today.date())
        return
    if missing_time:
        if st.button("勉強できる時間を変更", key="dashboard-missing-time"):
            open_settings(participant_id, "time", current_page=HOME_PAGE)
    else:
        try:
            conflicts = PlanVersionStatusService(db_path).list_time_conflicts(participant_id=participant_id, now=now, status=status)
        except Exception:
            logger.exception("Failed to inspect current time settings")
            st.caption("時間設定と学習計画を照合できませんでした。")
        else:
            if conflicts:
                st.warning(f"現在の時間設定では実行できない予定が{sum(map(len, conflicts.values()))}件あります。")
                if not status.unreflected_changes and st.button("学習計画を確認する", key="dashboard-time-conflicts"):
                    st.switch_page(PAGE_TARGETS[PLAN_PAGE])

    try:
        plan_items = plans_repository.list_items(participant_id=participant_id, plan_id=active_plan.id)
        today_items = visible_today_items(visible_plan_items(active_plan, plan_items), targets, now=now)
        plan_results = results_repository.list_plan_results(participant_id=participant_id, plan_id=active_plan.id)
    except Exception:
        logger.exception("Failed to load today's plan items")
        st.error("今日の学習予定を読み込めませんでした。")
    else:
        if today_items:
            _render_today_items(
                today_items, plan_results, targets, detailed=active_plan.time_mode == PlanningTimeMode.DETAILED,
            )
        else:
            st.caption("今日の学習予定はありません。")
    _render_weekly_report(db_path, participant_id, local_today.date())


def _render_today_items(
    today_items: list[PlanItem], plan_results: dict[int, StudyResult], targets: list[StudyTarget], *, detailed: bool,
) -> None:
    today_results = {item.id: plan_results.get(item.id) for item in today_items}
    counts = Counter(
        result.status if result is not None else None
        for result in today_results.values()
    )
    total = len(today_items)
    completed = counts[StudyResultStatus.COMPLETED]
    percentage = round(completed * 100 / total)

    metric_columns = st.columns(3 if detailed else 2, wrap=False)
    metric_columns[0].metric("予定", f"{total}件")
    if detailed:
        metric_columns[1].metric("予定時間", f"{sum(item.planned_minutes for item in today_items)}分")
    metric_columns[-1].metric("今日の達成率", f"{percentage}%")

    breakdown = [f"完了 {completed}/{total}件"]
    for status, label in ((StudyResultStatus.PARTIAL, "途中まで"), (StudyResultStatus.NOT_DONE, "未着手"), (None, "未記録")):
        if counts[status]:
            breakdown.append(f"{label} {counts[status]}件")
    st.progress(percentage, text=" · ".join(breakdown))
    targets_by_id = {target.id: target for target in targets}
    for group in group_adjacent_plan_items(today_items):
        first, last = group[0], group[-1]
        target = targets_by_id[first.study_target_id]
        statuses = [
            result.status if (result := today_results[item.id]) is not None else None
            for item in group
        ]
        with st.container(border=True):
            time_prefix = (
                f"{format_time(first.start_at)}〜{format_time(last.end_at)}｜"
                if detailed and first.start_at is not None else ""
            )
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                st.markdown(f"**{time_prefix}{target.title}**", width="content")
                render_study_statuses(statuses)
            work = format_plan_items_work(items=group, target=target)
            details = (
                [] if work == target.title
                else [work.removeprefix(f"{target.title} ").removeprefix(f"{target.title}｜")]
            )
            if detailed:
                details.append(f"予定 {sum(item.planned_minutes for item in group)}分")
            if len(group) > 1:
                details.append(f"{len(group)}件の予定")
            if details:
                st.caption(" · ".join(details))
            if len(group) > 1:
                with st.expander("予定の内訳"):
                    for item, status in zip(group, statuses, strict=True):
                        prefix = (
                            f"{format_time(item.start_at)}〜{format_time(item.end_at)}｜"
                            if detailed and item.start_at is not None else ""
                        )
                        minutes = f" · {item.planned_minutes}分" if detailed else ""
                        label = RESULT_LABELS[status] if status is not None else "未記録"
                        st.write(f"{prefix}{format_plan_item_work(item=item, target=target)}{minutes} · {label}")
