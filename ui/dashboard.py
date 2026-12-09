from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import streamlit as st

from domain.enums import AttemptStage, StudyResultStatus
from domain.models import PlanItem
from domain.time_rules import to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.learning_policy_repository import LearningPolicyRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from ui.formatters import format_datetime, format_plan_item_work, format_time
from ui.navigation import PAGE_TARGETS
from ui.readiness import has_available_time

logger = logging.getLogger(__name__)

RESULT_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "やらなかった",
}


def _navigate_to_settings(section: str, participant_id: str) -> None:
    st.session_state[
        f"manasuke_learning_settings_section_{participant_id}"
    ] = section
    st.switch_page(PAGE_TARGETS["学習設定"])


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
    today = to_jst(now).date()
    targets_repository = StudyTargetRepository(db_path)
    goals_repository = GoalRepository(db_path)
    policies_repository = LearningPolicyRepository(db_path)
    availability_repository = AvailabilityRepository(db_path)
    plans_repository = PlanRepository(db_path)
    results_repository = StudyResultRepository(db_path)

    try:
        targets = targets_repository.list_active_by_participant(
            participant_id
        )
        goals = goals_repository.list_active_by_participant(
            participant_id
        )
        policies = policies_repository.list_by_participant(
            participant_id
        )
        weekly_times = availability_repository.list_available_times(
            participant_id
        )
        extra_times = availability_repository.list_extra_available_times(
            participant_id
        )
        status = PlanVersionStatusService(db_path).get_status(
            participant_id=participant_id,
            now=now,
        )
        active_attempt = PlanGenerationApplicationService(
            db_path=db_path
        ).get_active_attempt(participant_id=participant_id)
        has_plan_history = bool(
            plans_repository.list_by_participant(participant_id)
        )
    except Exception:
        logger.exception("Failed to load dashboard data")
        st.error("ホーム画面の情報を読み込めませんでした。時間をおいて再度お試しください。")
        return

    policies_by_target = {
        policy.study_target_id: policy for policy in policies
    }
    policies_ready = bool(targets) and all(
        target.id in policies_by_target for target in targets
    )
    availability_ready = has_available_time(
        weekly_times,
        extra_times,
        now=now,
    )
    plan = status.active_plan or status.next_plan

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

    if not has_plan_history:
        st.subheader("学習を始める準備")
        st.write(
            "必要な設定を確認し、準備ができたら学習計画を作成しましょう。"
            "目標の登録は任意です。各項目はいつでも見直せます。"
        )
        first_step_ready = bool(targets) and policies_ready
        first_row = st.columns(2)
        with first_row[0]:
            _setup_step(
                number=1,
                title="学習対象と学習方針",
                status=(
                    "設定済み"
                    if first_step_ready
                    else "未設定・確認が必要です"
                ),
                section="targets",
                action="学習対象を確認する",
                participant_id=participant_id,
            )
        with first_row[1]:
            _setup_step(
                number=2,
                title="目標（任意）",
                status=(
                    f"設定済み：{len(goals)}件"
                    if goals
                    else "任意：まだ設定していません"
                ),
                section="goals",
                action="目標を設定する",
                participant_id=participant_id,
            )

        second_row = st.columns(2)
        with second_row[0]:
            _setup_step(
                number=3,
                title="学習できる時間",
                status="設定済み" if availability_ready else "未設定",
                section="time",
                action="学習できる時間を設定する",
                participant_id=participant_id,
            )
        with second_row[1]:
            _setup_step(
                number=4,
                title="学習計画",
                status="まだ計画はありません",
                section="plan",
                action="学習計画を作成する",
                participant_id=participant_id,
            )
        return

    if not targets:
        st.warning("有効な学習対象がありません。学習対象を追加して計画を見直しましょう。")
        if st.button(
            "学習対象を設定する",
            key="dashboard-missing-target",
            type="primary",
        ):
            _navigate_to_settings("targets", participant_id)
    elif not policies_ready:
        st.warning("学習方針を確認してください。学習計画の作成に必要な設定が不足しています。")
        if st.button(
            "学習方針を確認する",
            key="dashboard-missing-policy",
            type="primary",
        ):
            _navigate_to_settings("targets", participant_id)

    if not availability_ready:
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

    if status.active_has_changes or status.next_has_changes:
        st.warning(
            "学習設定が変更されています。現在の条件が計画に反映されているか確認し、必要に応じて再計画してください。"
        )

    active_plan = status.active_plan
    today_items: list[PlanItem] = []
    upcoming_items: list[PlanItem] = []
    if active_plan is not None:
        try:
            plan_items = plans_repository.list_items(
                participant_id=participant_id,
                plan_id=active_plan.id,
            )
            today_items = [
                item
                for item in plan_items
                if to_jst(item.start_at).date() == today
                and not item.is_cancelled
            ]
            upcoming_items = sorted(
                (
                    item
                    for item in plan_items
                    if not item.is_cancelled and item.end_at > now
                ),
                key=lambda item: (item.start_at, item.id),
            )
            today_results = {
                item.id: results_repository.get_by_plan_item(
                    participant_id=participant_id,
                    plan_item_id=item.id,
                )
                for item in today_items
            }
        except Exception:
            logger.exception("Failed to load today's plan items")
            st.error("今日の学習予定を読み込めませんでした。")
            return
    else:
        today_results = {}

    recorded_count = sum(
        result is not None for result in today_results.values()
    )
    today_minutes = sum(item.planned_minutes for item in today_items)

    st.subheader("今日の予定")
    metric_columns = st.columns(3)
    metric_columns[0].metric("予定", f"{len(today_items)}件")
    metric_columns[1].metric("予定時間", f"{today_minutes}分")
    metric_columns[2].metric(
        "記録入力",
        f"{recorded_count}/{len(today_items)}件",
    )
    if today_items:
        st.progress(
            recorded_count / len(today_items),
            text="記録の入力状況（学習の達成率ではありません）",
        )
        targets_by_id = {target.id: target for target in targets}
        for item in sorted(today_items, key=lambda value: (value.start_at, value.id)):
            target = targets_by_id.get(item.study_target_id)
            if target is None:
                continue
            result = today_results[item.id]
            result_label = (
                "未記録"
                if result is None
                else RESULT_LABELS[result.status]
            )
            with st.container(border=True):
                st.markdown(
                    f"**{format_time(item.start_at)}〜{format_time(item.end_at)}｜"
                    f"{target.title}**"
                )
                st.caption(
                    f"{format_plan_item_work(item=item, target=target)}"
                    f"　・予定 {item.planned_minutes}分　・記録 {result_label}"
                )
    else:
        st.info("今日の学習予定はありません。")

    if upcoming_items and active_plan is not None:
        next_item = upcoming_items[0]
        next_target = next(
            (target for target in targets if target.id == next_item.study_target_id),
            None,
        )
        if next_target is not None:
            st.info(
                "次に取り組む予定："
                f"{format_datetime(next_item.start_at)}　"
                f"{format_plan_item_work(item=next_item, target=next_target)}"
            )


