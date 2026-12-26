from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta

import streamlit as st

from domain.enums import (
    AttemptStage,
    GoalMode,
    PlanItemOrigin,
    PlanningTimeMode,
    PlanOperationType,
    StudyTargetKind,
)
from domain.time_rules import now_jst, to_jst
from planning.target_coverage import TargetWorkState, target_work_state
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.plan_repository import (
    PlanRepository,
)
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import (
    PlanVersionStatusService,
)
from ui.chat import guide_is_active, render_chat, select_chat_group, select_chat_task
from ui.chat_guide import SELECT_GROUP_LABEL, SELECT_TASK_LABEL
from ui.formatters import (
    format_datetime,
    format_plan_item_work,
    format_plan_items_work,
    format_time,
    group_adjacent_plan_items,
)
from ui.messages import (
    user_message_for_exception,
)
from ui.navigation import PLAN_PAGE, open_settings, render_navigation
from ui.notifications import show_flash
from ui.plan_coverage import (
    display_target_names,
    summarize_plan_targets,
    visible_plan_items,
)
from ui.readiness import has_available_time, missing_plan_setup, visible_attempt
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import require_participant
from ui.study_status import render_study_statuses

logger = logging.getLogger(
    __name__
)


def navigate_to_settings(section: str) -> None:
    open_settings(participant_id, section)


def plan_error_context(status):
    plan_ids = tuple(sorted(p.id for p in (status.active_plan, *status.future_plans) if p is not None))
    return status.current_version, plan_ids


def render_generation_error(exc: Exception) -> None:
    global generation_error_rendered
    generation_error_rendered = True
    try:
        status = PlanVersionStatusService(db_path).get_status(participant_id=participant_id, now=now_jst())
        names = display_target_names(study_target_repository.list_by_participant(participant_id))
        context = plan_error_context(status)
        message = user_message_for_exception(exc, target_names=names, has_existing_plan=bool(context[1]))
        st.session_state[plan_error_key] = (context, message)
    except Exception:
        logger.exception("Failed to resolve plan generation error context")
        message = user_message_for_exception(exc)
    st.error(message)


def clear_generation_error() -> None:
    st.session_state.pop(plan_error_key, None)


def render_preflight(
    operation_type: PlanOperationType, *, reference_time: datetime | None = None,
) -> bool:
    """Return whether the selected generation conditions must be reviewed."""
    try:
        preview = generation_service.preview(
            participant_id=participant_id, operation_type=operation_type,
            now=now_jst(), started_at=reference_time,
        )
    except Exception as exc:
        logger.error("Plan preflight failed (%s)", type(exc).__name__)
        st.warning(user_message_for_exception(exc))
        return False
    for message in preview.messages:
        st.warning(message)
    if preview.blocked:
        if st.button("学習タスクを見直す", key=f"preflight-targets-{operation_type.value}"):
            navigate_to_settings("targets")
        if st.button("学習できる時間を見直す", key=f"preflight-time-{operation_type.value}"):
            navigate_to_settings("time")
    return preview.blocked


def request_plan_generation(operation_type: PlanOperationType) -> None:
    clear_generation_error()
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
            if result.preflight_messages:
                st.session_state[f"plan-preflight-flash-{participant_id}"] = result.preflight_messages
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
        logger.error("Plan generation failed (%s)", type(exc).__name__)
        render_generation_error(exc)


def render_clear_plan() -> None:
    with st.popover("計画をクリア", icon=":material/delete_sweep:"):
        st.write("現在の計画と適用予定の計画を消去します。")
        if active_attempt is not None:
            st.caption("進行中の計画作成も中止します。")
        if not st.button("クリアを実行", key="clear-study-plans", type="primary"):
            return
        try:
            cleared = plan_repository.clear_plans(participant_id=participant_id, now=now_jst())
        except sqlite3.Error:
            logger.exception("Failed to clear study plans")
            st.error("学習計画をクリアできませんでした。時間をおいてもう一度お試しください。")
            return
        clear_generation_error()
        if cleared:
            st.session_state[f"plan-generation-flash-{participant_id}"] = "学習計画をクリアしました。"
        else:
            st.session_state[f"plan-clear-info-flash-{participant_id}"] = "クリアできる学習計画はありません。"
        st.rerun()


st.set_page_config(
    page_title="学習計画 | Manasuke",
    page_icon=APP_ICON_PATH,
    layout="wide",
    initial_sidebar_state="collapsed",
)

participant_id = require_participant()
render_navigation("学習計画")
db_path = get_db_path()
now = now_jst()
plan_error_key = f"plan-generation-error-{participant_id}"
generation_error_rendered = False
show_flash(f"plan-generation-flash-{participant_id}")
show_flash(f"plan-clear-info-flash-{participant_id}", kind="info")
for message in st.session_state.pop(f"plan-preflight-flash-{participant_id}", ()):
    st.warning(message)
render_chat(participant_id=participant_id, db_path=db_path, current_page=PLAN_PAGE)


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

# =========================================
# 進行中Attemptの復元
# =========================================

# AttemptRepository.start atomically abandons the stale attempt on retry.
active_attempt = visible_attempt(
    generation_service.get_active_attempt(participant_id=participant_id),
    now=now_jst(),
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

        render_preflight(active_attempt.operation_type, reference_time=active_attempt.started_at)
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
                clear_generation_error()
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
                    logger.error("Plan generation resume failed (%s)", type(exc).__name__)
                    render_generation_error(exc)

    elif active_attempt.stage == AttemptStage.SCHEDULING:
        # A help-driven visit is read-only, including subsequent reruns.
        deferred_key = f"manasuke_chat_{participant_id}_deferred_plan_attempt"
        if guide_is_active(participant_id):
            st.session_state[deferred_key] = active_attempt.id
        if st.session_state.get(deferred_key) == active_attempt.id:
            st.info("学習する日時を調整しています。")
            resume = st.button("計画生成を続行", type="primary")
        else:
            resume = True
        try:
            if resume:
                clear_generation_error()
                with st.spinner("学習する日時を調整しています。"):
                    result = generation_service.resume_scheduling(
                        participant_id=participant_id,
                        attempt_id=active_attempt.id,
                        now=now_jst(),
                    )
                if result.succeeded:
                    st.session_state.pop(deferred_key, None)
                    st.session_state[f"plan-generation-flash-{participant_id}"] = (
                        "学習計画を作成しました。"
                    )
                    st.rerun()
        except Exception as exc:
            logger.error("Plan generation resume failed (%s)", type(exc).__name__)
            render_generation_error(exc)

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


previous_error = st.session_state.get(plan_error_key)
if previous_error is not None:
    if previous_error[0] != plan_error_context(version_status):
        clear_generation_error()
    elif not generation_error_rendered:
        st.error(previous_error[1])


display_plans = {}
if version_status.active_plan is not None:
    display_plans["現在の学習計画"] = version_status.active_plan
for future_plan in version_status.future_plans:
    label = "適用予定の学習計画"
    if len(version_status.future_plans) > 1:
        label += f"（第{future_plan.version_no}版・{format_datetime(future_plan.effective_from)}から）"
    display_plans[label] = future_plan

# The latest generated applicable plan is immediately visible, including
# plans whose effective time has not arrived yet.
plan = (
    version_status.future_plans[-1]
    if version_status.future_plans
    else version_status.active_plan
)

if version_status.next_plan is not None:
    st.info(
        "次の学習計画は"
        f"{format_datetime(version_status.next_plan.effective_from)}から適用されます。"
    )

if plan is None:
    st.subheader("学習計画を作成")
    st.write(
        "学習タスク・学習できる時間・目標をもとに、7日間の予定を作成します。"
    )
    if active_attempt is not None:
        render_clear_plan()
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
    time_settings = participant_repository.get_time_settings(participant_id)
    time_mode = time_settings.mode if time_settings is not None else None
    has_available_time_config = has_available_time(
        weekly_times,
        extra_times,
        now=now,
    )
    missing = missing_plan_setup(
        has_targets=has_active_targets, mode=time_mode, has_time=has_available_time_config
    )
    if "targets" in missing:
        st.warning(
            "計画を作成するには、有効な学習タスクが必要です。"
        )
        if st.button(
            "学習タスクを設定する",
            key="plan-setup-targets",
            type="primary",
        ):
            navigate_to_settings("targets")
    if "mode" in missing:
        st.warning("計画を作る前に時間設定モードを選んでください。")
        if st.button(
            "時間設定モードを選ぶ",
            key="plan-setup-time-mode",
        ):
            navigate_to_settings("time")
    if "availability" in missing:
        st.warning(
            "学習できる時間が設定されていません。毎週の時間、または日付指定の追加時間を設定してください。"
        )
        if st.button(
            "学習できる時間を設定する",
            key="plan-setup-availability",
        ):
            navigate_to_settings("time")

    if missing:
        st.stop()

    blocked = render_preflight(PlanOperationType.INITIAL) if active_attempt is None else False
    if st.button(
        "学習計画を作成する",
        type="primary",
        disabled=(
            version_status.next_plan is not None
            or active_attempt is not None
            or blocked
        ),
    ):
        request_plan_generation(PlanOperationType.INITIAL)

    st.stop()

if len(display_plans) > 1:
    labels = list(display_plans)
    selected = st.radio(
        "表示する計画",
        options=labels,
        index=len(labels) - 1,
        horizontal=True,
        key=f"plan-view-{participant_id}-{plan.id}",
    )
    plan = display_plans[selected]

can_select_chat_task = plan in (version_status.active_plan, version_status.next_plan)
if plan == version_status.active_plan:
    st.subheader("現在の学習計画")
else:
    st.subheader("適用予定の学習計画")

with st.container(horizontal=True):
    with st.popover(
        "再計画",
        type="primary",
        icon=":material/calendar_month:",
        disabled=active_attempt is not None,
    ):
        start_labels = {
            PlanOperationType.REPLAN_NOW: "今から（現在以降の予定を見直す）",
            PlanOperationType.REPLAN_TOMORROW: "明日から（今日の予定を残す）",
        }
        operation = st.radio("いつから見直すか", tuple(start_labels), format_func=start_labels.__getitem__)
        blocked = render_preflight(operation) if active_attempt is None else False
        if st.button("再計画を実行", type="primary", disabled=blocked):
            request_plan_generation(operation)
    render_clear_plan()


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
    logger.exception("Failed to load plan items")
    st.error(
        "計画を読み込めませんでした。"
    )

    st.stop()


try:
    plan_results = StudyResultRepository(db_path).list_plan_results(participant_id=participant_id, plan_id=plan.id)
except Exception:
    logger.exception("Failed to load recorded plan outcomes")
    plan_results = None


targets_by_id = {
    target.id: target
    for target in study_targets
}


try:
    conflicts = PlanVersionStatusService(db_path).list_time_conflicts(
        participant_id=participant_id, now=now, status=version_status,
    ).get(plan.id, [])
    if conflicts:
        st.warning("現在の時間設定では実行できない予定があります。")
        for item in conflicts:
            st.caption(
                f"{format_datetime(item.start_at)}〜{format_time(item.end_at)}｜"
                f"{format_plan_item_work(item=item, target=targets_by_id[item.study_target_id])}"
            )
    elif plan.source_planning_data_version != version_status.current_version:
        st.warning("学習設定が変更されています。必要に応じて再計画してください。")
    if plan_repository.uses_reference_allocation(participant_id=participant_id, plan_id=plan.id):
        st.info("AIの提案を検証できなかったため、条件を満たす計画を作成しました。")
except Exception:
    logger.exception("Failed to inspect saved plan")
    st.warning("現在の時間設定と計画の配分情報を確認できませんでした。")


items_by_date: dict[
    date,
    list,
] = {}

visible_items = visible_plan_items(plan, plan_items)
for item in visible_items:
    local_date = item.study_date
    if local_date is None:
        assert item.start_at is not None
        local_date = to_jst(item.start_at).date()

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
active_target_ids = {target.id for target in study_targets if target.archived_at is None}
active_plan_items = [
    item for item in visible_items
    if not item.is_cancelled and item.study_target_id in active_target_ids
]
with st.container(border=True):
    st.caption(f"計画の版：{plan.version_no} ｜ 設定版：{plan.source_planning_data_version}（現在 {version_status.current_version}）")
    st.caption(
        "対象期間："
        f"{format_datetime(plan.effective_from)}〜"
        f"{format_datetime(plan.horizon_end)}"
    )
    overview = st.columns(2)
    overview[0].metric("予定", f"{len(active_plan_items)}件")
    if plan.time_mode == PlanningTimeMode.DETAILED:
        overview[1].metric(
            "予定時間の合計",
            f"{sum(item.planned_minutes for item in active_plan_items)}分",
        )
    else:
        overview[1].metric("時間設定", "日別の学習量")

    summary_by_target = summarize_plan_targets(visible_items)
    names = display_target_names(study_targets)
    active_targets = [target for target in study_targets if target.archived_at is None or target.id in summary_by_target]
    try:
        goals = GoalRepository(db_path).list_active_by_participant(participant_id)
        theme_completed = StudyResultRepository(db_path).sum_theme_actual_minutes_by_target(participant_id=participant_id)
        work_states = {target.id: target_work_state(target, goals, theme_completed) for target in active_targets}
    except Exception:
        logger.exception("Failed to resolve target work states")
        work_states = {}
    future_summaries = []
    if plan == version_status.active_plan:
        try:
            for future in version_status.future_plans:
                other_items = plan_repository.list_items(participant_id=participant_id, plan_id=future.id)
                future_summaries.append((future, summarize_plan_targets(visible_plan_items(future, other_items))))
        except Exception:
            logger.exception("Failed to load upcoming target coverage")
    with st.expander("学習タスクごとの7日間の予定"):
        for target in active_targets:
            summary = summary_by_target.get(target.id)
            count = summary.count if summary else 0
            if count:
                details = "、".join(f"{day.month}/{day.day}" for day in summary.dates)
                message = f"{names[target.id]}｜予定 {count}件（{details}）"
                if target.archived_at is not None:
                    message += "・現在はアーカイブ済み"
                elif target.kind == StudyTargetKind.THEME:
                    if plan_results is not None:
                        target_items = [item for item in visible_items if item.study_target_id == target.id and not item.is_cancelled]
                        recorded = sum(item.id in plan_results for item in target_items)
                        if recorded:
                            message += f"・記録済み {recorded}件"
                        upcoming = [item.study_date or to_jst(item.start_at).date() for item in target_items
                                    if item.id not in plan_results and (
                                        item.study_date >= now.date() if item.study_date is not None else item.start_at >= now
                                    )]
                        if upcoming:
                            first = min(upcoming)
                            message += f"・次の予定 {first.month}/{first.day}"
                    if work_states.get(target.id) == TargetWorkState.COMPLETED:
                        message += "・時間目標を達成済み"
            else:
                message = f"{names[target.id]}｜予定 0件"
                if summary and summary.cancelled_count:
                    message += f"（取消 {summary.cancelled_count}件）"
                if work_states.get(target.id) == TargetWorkState.COMPLETED:
                    message += "・時間目標を達成したため今回の追加予定なし" if target.kind == StudyTargetKind.THEME else "・現在は完了済み"
                elif work_states.get(target.id) == TargetWorkState.ARCHIVED:
                    message += "・現在はアーカイブ済み"
                elif plan.source_planning_data_version != version_status.current_version:
                    message += "・設定変更前の計画"
                elif work_states.get(target.id) == TargetWorkState.INVALID:
                    message += "・学習設定の確認が必要"
                else:
                    message += "・この版には有効な予定がありません"
                for future, future_summary in future_summaries:
                    scheduled = future_summary.get(target.id)
                    if scheduled and scheduled.count:
                        first = scheduled.dates[0]
                        message += f"・適用予定の第{future.version_no}版に{scheduled.count}件（初回 {first.month}/{first.day}）"
                        break
            st.caption(message)

for day_offset in range((end_date - start_date).days + 1):
    study_date = start_date + timedelta(days=day_offset)
    day_items = sorted(
        items_by_date.get(study_date, []),
        key=lambda item: (
            item.sequence_in_day
            if item.sequence_in_day is not None
            else item.start_at,
            item.id,
        ),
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
        and item.study_target_id in active_target_ids
    ]
    total_minutes = sum(item.planned_minutes for item in active_items)
    target_minutes = plan.target_minutes_for_date(study_date)
    count_label = f"予定：{len(active_items)}件"
    if plan.time_mode == PlanningTimeMode.DETAILED:
        count_label += f"・{total_minutes}分"
    st.caption(count_label)
    if (
        plan.time_mode == PlanningTimeMode.DAILY_TARGET
        and target_minutes is not None
        and total_minutes > target_minutes
    ):
        st.warning("設定した目安より課題が多めです")

    if not day_items:
        st.caption("この日の予定はありません。")
        continue

    for group in group_adjacent_plan_items(day_items):
        item = group[0]
        last_item = group[-1]
        target = targets_by_id.get(item.study_target_id)
        if target is None:
            continue

        statuses = [
            result.status if plan_results is not None and (result := plan_results.get(entry.id)) is not None else None
            for entry in group
        ]
        selectable = can_select_chat_task and not item.is_cancelled
        with st.container(border=True, gap="xsmall"):
            with st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center"):
                with st.container(gap="xxsmall"):
                    if plan.time_mode == PlanningTimeMode.DETAILED:
                        with st.container(horizontal=True, gap="small"):
                            st.markdown(
                                f"**{format_time(item.start_at)}〜"
                                f"{format_time(last_item.end_at)}**",
                                width=140,
                            )
                            work = st.container(gap="xxsmall")
                    else:
                        work = st.container(gap="xxsmall")

                    with work:
                        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                            st.markdown(format_plan_items_work(items=group, target=target), width="content")
                            render_study_statuses(statuses)
                        details = [f"{len(group)}件"] if len(group) > 1 else []
                        if plan.time_mode == PlanningTimeMode.DETAILED:
                            details.append(f"{sum(entry.planned_minutes for entry in group)}分")
                        if details:
                            st.caption("・".join(details))
                        if target.archived_at is not None:
                            st.caption("アーカイブ済み")
                        if item.is_cancelled:
                            st.warning("キャンセル済み")
                        else:
                            origins = {entry.origin for entry in group}
                            if PlanItemOrigin.USER_MODIFIED in origins:
                                st.caption("自分で変更した予定")
                            if PlanItemOrigin.USER_CREATED in origins:
                                st.caption("自分で追加した予定")

                if selectable:
                    if len(group) == 1:
                        st.button(
                            SELECT_TASK_LABEL, key=f"plan-item-chat-{item.id}",
                            on_click=select_chat_task, args=(participant_id, item.id),
                            width="content",
                        )
                    elif plan == version_status.active_plan and target.archived_at is None:
                        st.button(
                            SELECT_GROUP_LABEL, key=f"plan-group-chat-{item.id}",
                            on_click=select_chat_group, args=(participant_id, group),
                            width="content",
                        )

            if selectable and len(group) > 1:
                with st.expander(
                    "個別の予定を選ぶ", key=f"plan-group-select-{item.id}",
                    on_change="rerun",
                ):
                    for entry, result_status in zip(group, statuses, strict=True):
                        prefix = (
                            f"{format_time(entry.start_at)}〜{format_time(entry.end_at)}｜"
                            if entry.start_at is not None
                            else f"{entry.sequence_in_day + 1}番目｜"
                        )
                        with st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center", gap="xsmall"):
                            with st.container(horizontal=True, vertical_alignment="center", gap="xsmall"):
                                st.caption(prefix + format_plan_item_work(item=entry, target=target), width="content")
                                render_study_statuses((result_status,))
                            st.button(
                                SELECT_TASK_LABEL, key=f"plan-item-chat-{entry.id}",
                                on_click=select_chat_task, args=(participant_id, entry.id),
                                width="content",
                            )


if not plan_items:
    st.info(
        "この計画には予定がありません。"
    )
