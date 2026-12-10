from __future__ import annotations

import logging
import sqlite3
from datetime import date, timedelta

import streamlit as st

from domain.enums import (
    AttemptStage,
    GoalMode,
    PlanItemOrigin,
    PlanOperationType,
)
from domain.time_rules import now_jst, to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.plan_repository import (
    PlanRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import (
    PlanVersionStatusService,
)
from ui.formatters import (
    format_datetime,
    format_plan_items_work,
    format_time,
    group_adjacent_plan_items,
)
from ui.messages import (
    user_message_for_exception,
)
from ui.navigation import render_navigation
from ui.readiness import has_available_time
from ui.runtime import get_db_path
from ui.session import require_participant

logger = logging.getLogger(
    __name__
)


def navigate_to_settings(section: str) -> None:
    st.session_state[
        f"manasuke_learning_settings_section_{participant_id}"
    ] = section
    st.switch_page("pages/01_learning_settings.py")


def request_plan_generation(operation_type):
    try:
        with st.spinner(
            "学習計画を作っています..."
        ):
            result = generation_service.generate(
                participant_id=participant_id,
                operation_type=operation_type,
                now=now_jst(),
            )

        if result.succeeded:
            st.session_state[
                f"plan-generation-flash-{participant_id}"
            ] = "学習計画を作成しました。"
            st.rerun()

        elif result.awaiting_goal_decision:
            # 判断待ち画面を表示するため再実行
            st.rerun()

        else:
            st.error("計画を完成できませんでした。条件を見直して、もう一度お試しください。")

    except Exception as exc:
        logger.exception(
            "Plan generation failed"
        )
        st.error(
            user_message_for_exception(exc)
        )


st.set_page_config(
    page_title="学習計画 | Manasuke",
    page_icon="📅",
    layout="wide",
)

render_navigation("学習計画")

participant_id = require_participant()
db_path = get_db_path()
now = now_jst()


plan_repository = PlanRepository(
    db_path
)

participant_repository = (
    ParticipantRepository(
        db_path
    )
)

study_target_repository = (
    StudyTargetRepository(
        db_path
    )
)

generation_service = (
    PlanGenerationApplicationService(
        db_path=db_path
    )
)


st.title(
    "学習計画"
)

generation_flash = st.session_state.pop(
    f"plan-generation-flash-{participant_id}",
    None,
)
if generation_flash:
    st.success(generation_flash)

# =========================================
# 進行中Attemptの復元
# =========================================

active_attempt = generation_service.get_active_attempt(
    participant_id=participant_id,
)

if active_attempt is not None:

    if (
        active_attempt.stage
        == AttemptStage.AWAITING_GOAL_DECISION
    ):
        st.warning(
            "目標の期限条件を選んでください。"
            "計画上の条件を選択するもので、実際の達成を保証するものではありません。"
        )

        goals = generation_service.list_goals_for_decision(
            participant_id=participant_id,
        )

        if not goals:
            st.error(
                "選択対象のGoalが見つかりません。"
                "設定と生成状態を確認してください。"
            )

        else:
            with st.form(
                key=f"goal_decision_{active_attempt.id}"
            ):
                goal_modes = {}
                goal_mode_labels = {
                    GoalMode.STRICT: (
                        "期限内に終えられることを計画の必須条件にする"
                    ),
                    GoalMode.BEST_EFFORT: (
                        "期限内の達成を目指すが、必須条件にはしない"
                    ),
                }

                for goal in goals:
                    selected = st.radio(
                        goal.title,
                        options=list(GoalMode),
                        format_func=lambda value: goal_mode_labels[value],
                        horizontal=True,
                        key=(
                            f"goal_mode_"
                            f"{active_attempt.id}_"
                            f"{goal.id}"
                        ),
                        help="期限条件によって計画の立て方が変わります。実際に目標を達成できることを保証するものではありません。",
                    )

                    goal_modes[goal.id] = selected

                submitted = st.form_submit_button(
                    "この条件で計画生成を続行",
                    type="primary",
                )

            if submitted:
                try:
                    with st.spinner(
                        "選択内容を検証し、"
                        "計画生成を再開しています..."
                    ):
                        result = (
                            generation_service
                            .continue_after_goal_decision(
                                participant_id=participant_id,
                                attempt_id=active_attempt.id,
                                goal_modes=goal_modes,
                                now=now_jst(),
                            )
                        )

                    if result.succeeded:
                        st.session_state[
                            f"plan-generation-flash-{participant_id}"
                        ] = "学習計画を作成しました。"
                        st.rerun()

                    else:
                        st.error(
                            "計画を完成できませんでした。"
                        )

                except Exception as exc:
                    logger.exception(
                        "Plan generation resume failed"
                    )
                    st.error(
                        user_message_for_exception(exc)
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

try:
    version_status = PlanVersionStatusService(
        db_path
    ).get_status(
        participant_id=participant_id,
        now=now_jst(),
    )

except Exception:
    logger.exception(
        "Failed to resolve plan version status"
    )
    st.error(
        "学習計画の状態を確認できませんでした。"
    )
    st.stop()


plan = version_status.active_plan

if version_status.next_plan is not None:
    if plan is None:
        plan = version_status.next_plan
        st.info(
            "これから適用される学習計画があります。"
            f" 適用開始：{format_datetime(plan.effective_from)}。"
            "開始前の計画は今日から利用できる計画とは異なります。"
        )
    else:
        st.info(
            "次の学習計画は"
            f"{format_datetime(version_status.next_plan.effective_from)}から適用されます。"
        )
    if version_status.next_has_changes:
        st.warning(
            "適用予定の計画は古い設定で"
            "作成されています。"
            "再計画をおすすめします。"
        )

if plan is None:
    st.subheader("学習計画を作成")
    st.write(
        "学習対象・学習できる時間・目標をもとに、7日間の予定を作成します。"
        "目標の登録は任意です。"
    )
    try:
        active_targets = study_target_repository.list_active_by_participant(
            participant_id
        )
        availability_repository = AvailabilityRepository(db_path)
        weekly_times = availability_repository.list_available_times(
            participant_id
        )
        extra_times = availability_repository.list_extra_available_times(
            participant_id
        )
    except (sqlite3.Error, ValueError):
        logger.exception("Failed to check plan setup readiness")
        st.error("計画作成に必要な設定を確認できませんでした。")
        st.stop()

    has_active_targets = bool(active_targets)
    has_available_time_config = has_available_time(
        weekly_times,
        extra_times,
        now=now,
    )
    if not has_active_targets:
        st.warning(
            "計画を作成するには、有効な学習対象が必要です。"
        )
        if st.button(
            "学習対象を設定する",
            key="plan-setup-targets",
            type="primary",
        ):
            navigate_to_settings("targets")
    if not has_available_time_config:
        st.warning(
            "学習できる時間が設定されていません。毎週の時間、または日付指定の追加時間を設定してください。"
        )
        if st.button(
            "学習できる時間を設定する",
            key="plan-setup-availability",
        ):
            navigate_to_settings("time")

    if not has_active_targets or not has_available_time_config:
        st.stop()

    if st.button(
        "学習計画を作成する",
        type="primary",
        disabled=(
            version_status.next_plan is not None
            or active_attempt is not None
        ),
    ):
        request_plan_generation(PlanOperationType.INITIAL)

    st.stop()

if version_status.active_plan is not None:
    st.subheader("現在の学習計画")
else:
    st.subheader("適用予定の学習計画")

replan_column_now, replan_column_tomorrow = st.columns(2)
with replan_column_now:
    if st.button(
        "今から再計画",
        type="primary",
        disabled=active_attempt is not None,
        width="stretch",
    ):
        request_plan_generation(PlanOperationType.REPLAN_NOW)
with replan_column_tomorrow:
    if st.button(
        "明日から再計画",
        disabled=active_attempt is not None,
        width="stretch",
    ):
        request_plan_generation(PlanOperationType.REPLAN_TOMORROW)
st.caption(
    "「今から」は現在以降の予定を見直し、「明日から」は今日の予定を残して明日以降を見直します。"
)


if (
    version_status.active_plan is not None
    and plan.source_planning_data_version
    != version_status.current_version
):
    st.warning(
        "学習設定が変更されています。\n\n"
        "この計画は以前の設定をもとに"
        "作成されています。"
        "現在の条件で有効かどうかは"
        "まだ検証されていません。"
        "再計画をおすすめします。"
    )


try:
    plan_items = (
        plan_repository.list_items(
            participant_id=(
                participant_id
            ),
            plan_id=(
                plan.id
            ),
        )
    )

    study_targets = (
        study_target_repository
        .list_by_participant(
            participant_id
        )
    )

except Exception:
    st.error(
        "計画を読み込めませんでした。"
    )

    st.stop()


targets_by_id = {
    target.id: target
    for target in study_targets
}


items_by_date: dict[
    date,
    list,
] = {}

for item in plan_items:
    local_date = (
        item.start_at
        .astimezone(
            now.tzinfo
        )
        .date()
    )

    items_by_date.setdefault(
        local_date,
        [],
    ).append(
        item
    )


st.divider()


st.subheader("7日間の予定")

WEEKDAY_LABELS = ("月", "火", "水", "木", "金", "土", "日")
start_date = to_jst(plan.effective_from).date()
end_date = to_jst(plan.horizon_end - timedelta(microseconds=1)).date()
summary_groups = [
    group
    for day_items in items_by_date.values()
    for group in group_adjacent_plan_items(
        day_items
    )
    if not group[0].is_cancelled
    and group[0].study_target_id in targets_by_id
]
with st.container(border=True):
    st.caption(
        "対象期間："
        f"{format_datetime(plan.effective_from)}〜"
        f"{format_datetime(plan.horizon_end)}"
    )
    overview = st.columns(2)
    overview[0].metric("予定カード", f"{len(summary_groups)}件")
    overview[1].metric(
        "予定時間の合計",
        f"{sum(item.planned_minutes for group in summary_groups for item in group)}分",
    )

for day_offset in range((end_date - start_date).days + 1):
    study_date = start_date + timedelta(days=day_offset)
    day_items = sorted(
        items_by_date.get(study_date, []),
        key=lambda item: (item.start_at, item.id),
    )

    label = (
        f"{study_date.month}月{study_date.day}日"
        f"（{WEEKDAY_LABELS[study_date.weekday()]}）"
    )
    if study_date == now_jst().date():
        label += "｜今日"
    st.markdown(f"### {label}")
    active_items = [
        item for item in day_items
        if not item.is_cancelled
        and item.study_target_id in targets_by_id
    ]
    active_groups = [
        group
        for group in group_adjacent_plan_items(
            day_items
        )
        if not group[0].is_cancelled
        and group[0].study_target_id in targets_by_id
    ]
    total_minutes = sum(item.planned_minutes for item in active_items)
    st.caption(f"予定カード：{len(active_groups)}件・合計{total_minutes}分")

    if not day_items:
        st.caption("この日の予定はありません。")
        continue

    for group in group_adjacent_plan_items(day_items):
        item = group[0]
        last_item = group[-1]
        target = targets_by_id.get(item.study_target_id)
        if target is None:
            continue

        with st.container(border=True):
            col_time, col_work = st.columns([1, 4])

            with col_time:
                st.write(
                    f"**{format_time(item.start_at)}〜"
                    f"{format_time(last_item.end_at)}**"
                )

            with col_work:
                st.write(
                    format_plan_items_work(
                        items=group,
                        target=target,
                    )
                )
                st.caption(
                    f"{sum(entry.planned_minutes for entry in group)}分"
                )

                if item.is_cancelled:
                    st.warning("キャンセル済み")
                else:
                    origins = {
                        entry.origin
                        for entry in group
                    }
                    if PlanItemOrigin.USER_MODIFIED in origins:
                        st.caption("自分で変更した予定")
                    if PlanItemOrigin.USER_CREATED in origins:
                        st.caption("自分で追加した予定")


if not plan_items:
    st.info(
        "この計画には予定がありません。"
    )


st.divider()

if (
    plan.source_planning_data_version
    == version_status.current_version
):
    st.caption(
        "計画作成時の設定バージョンと"
        "現在の設定バージョンは一致しています。"
    )

    st.caption(
        f"計画の版：{plan.version_no}  ｜  "
        "対象期間："
        f"{format_datetime(plan.effective_from)}"
        " 〜 "
        f"{format_datetime(plan.horizon_end)}"
    )