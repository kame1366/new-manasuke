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
from domain.models import ParticipantTimeSettings
from domain.study_cadence import StudyPattern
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
from repositories.reflection_repository import ReflectionRepository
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
from services.study_result_service import StudyResultService
from services.study_target_settings_service import (
    StudyTargetSettingsConflictError,
    StudyTargetSettingsService,
)
from ui.chat import (
    guide_is_active,
    open_chat_result,
    render_chat,
    select_chat_group,
    select_chat_task,
)
from ui.chat_guide import SELECT_GROUP_LABEL, SELECT_TASK_LABEL
from ui.formatters import (
    format_datetime,
    format_goal_deadline,
    format_plan_item_label,
    format_plan_item_work,
    format_plan_items_work,
    format_time,
    group_adjacent_plan_items,
)
from ui.learning_editor import editor_prefix, render_cadence
from ui.messages import (
    user_message_for_exception,
)
from ui.navigation import (
    HOME_PAGE,
    PAGE_TARGETS,
    PAUSED_CONTENTS_LABEL,
    PLAN_PAGE,
    open_settings,
    render_navigation,
)
from ui.notifications import show_flash
from ui.plan_coverage import (
    display_target_names,
    summarize_plan_targets,
    visible_plan_items,
)
from ui.planning_times import render_estimates, render_time_editor, render_time_summary
from ui.readiness import (
    REVIEW_CHANGED_PLAN,
    UNREFLECTED_CHANGES,
    has_available_time,
    missing_plan_setup,
    visible_attempt,
)
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import require_participant
from ui.study_status import render_study_statuses

logger = logging.getLogger(__name__)


def improvement_links(key: str) -> None:
    with st.container(horizontal=True, gap="small"):
        if st.button("学習内容・期限を見直す", key=f"{key}-targets"):
            open_settings(participant_id, "targets", current_page=PLAN_PAGE)
        if st.button("勉強できる時間を変更", key=f"{key}-time"):
            open_settings(participant_id, "time", current_page=PLAN_PAGE)


def render_preflight(operation: PlanOperationType, *, reference_time: datetime | None = None):
    try:
        preview = generation_service.preview(participant_id=participant_id, operation_type=operation,
                                             now=now_jst(), started_at=reference_time)
    except Exception as exc:
        logger.warning("Plan preflight failed (%s)", type(exc).__name__)
        st.warning(user_message_for_exception(exc))
        return True, ()
    selected = ()
    if preview.unrecorded_material:
        items = {item.id: item for item in preview.unrecorded_material}
        targets = {target.id: target for target in active_targets}
        selected_ids = st.multiselect(
            "記録し忘れた勉強はありますか？", tuple(items), key=f"replan-completed-{operation.value}",
            format_func=lambda item_id: format_plan_item_label(
                items[item_id], targets.get(items[item_id].study_target_id),
            ),
        )
        selected = tuple(items[item_id] for item_id in selected_ids)
        if len(selected) == 1:
            st.button("完了した範囲を記録", key="replan-record-result",
                      on_click=open_chat_result, args=(participant_id, selected[0]))
    for message in preview.messages:
        st.warning(message)
    if preview.messages:
        improvement_links(f"preflight-{operation.value}")
    return preview.blocked, selected


def record_generation_error(exc: Exception) -> None:
    names = display_target_names(active_targets)
    message = user_message_for_exception(exc, target_names=names, has_existing_plan=has_plan)
    st.session_state[plan_error_key] = (version_status.current_version, message, type(exc).__name__)
    st.rerun()


def generation_succeeded(result) -> None:
    st.session_state.pop(review_key, None)
    st.session_state.pop(setup_key, None)
    st.session_state[flash_key] = "新しい学習計画を作成しました"
    st.session_state[created_plan_key] = result.plan.id
    st.session_state[f"plan-preflight-flash-{participant_id}"] = result.preflight_messages
    st.rerun()


def request_plan_generation(operation_type: PlanOperationType, selected=()) -> None:
    st.session_state.pop(plan_error_key, None)
    current = now_jst()
    expected_state = (version_status.current_version, version_status.latest_saved_id)
    if selected:
        try:
            StudyResultService(db_path=db_path).record_replan_completions(
                participant_id=participant_id, selected=selected, now=current, expected_state=expected_state,
            )
            status = PlanVersionStatusService(db_path).get_status(participant_id=participant_id, now=current)
            expected_state = (status.current_version, status.latest_saved_id)
        except Exception:
            logger.warning("Could not save selected study results for replan")
            st.warning("完了を記録できませんでした。最新の予定を確認してもう一度お試しください。")
            return
    try:
        with st.spinner("学習計画を作成しています…"):
            result = generation_service.generate(
                participant_id=participant_id, operation_type=operation_type, now=current,
                expected_state=expected_state,
            )
        if result.succeeded:
            generation_succeeded(result)
        elif result.awaiting_goal_decision:
            st.rerun()
        else:
            st.error("計画を作成できませんでした。条件を見直して、もう一度お試しください。")
    except Exception as exc:
        logger.warning("Plan generation failed (%s)", type(exc).__name__)
        record_generation_error(exc)


def render_clear_plan() -> None:
    with st.popover("計画をクリア", icon=":material/delete_sweep:"):
        st.write("現在の計画と適用予定の計画を消去します。")
        if active_attempt is not None:
            st.caption("進行中の計画作成も中止します。")
        if st.button("クリアを実行", key="clear-study-plans", type="primary"):
            try:
                cleared = plan_repository.clear_plans(participant_id=participant_id, now=now_jst())
            except sqlite3.Error:
                logger.exception("Failed to clear study plans")
                st.error("学習計画をクリアできませんでした。時間をおいてもう一度お試しください。")
                return
            st.session_state.pop(plan_error_key, None)
            st.session_state.pop(review_key, None)
            if cleared:
                st.session_state[flash_key] = "学習計画をクリアしました。"
            else:
                st.session_state[f"plan-clear-info-flash-{participant_id}"] = "クリアできる学習計画はありません。"
            st.rerun()


def render_deadline_decision() -> None:
    st.warning("今の条件では、すべての期限までに終える計画を作れません。")
    blocked, _ = render_preflight(active_attempt.operation_type, reference_time=active_attempt.started_at)
    goals = generation_service.list_goals_for_decision(participant_id=participant_id)
    if not goals:
        st.error("期限を確認できませんでした。学習内容を見直してください。")
        return
    with st.form(key=f"goal_decision_{active_attempt.id}"):
        goal_modes = {}
        labels = {
            GoalMode.STRICT: "期限までに終えることを必須にする",
            GoalMode.BEST_EFFORT: "期限までにできる限り進める",
        }
        names = {target.id: target.title for target in active_targets}
        for goal in goals:
            name = names.get(goal.study_target_id, goal.title)
            title = goal.title if name == goal.title else f"{name} · {goal.title}"
            goal_modes[goal.id] = st.radio(f"{title}（{format_goal_deadline(goal)}）", list(GoalMode),
                                           format_func=labels.__getitem__, index=None,
                                           key=f"goal-mode-{active_attempt.id}-{goal.id}")
        st.caption("選んだ条件で計画を作ります。登録した期限はそのまま使います。")
        submitted = st.form_submit_button("計画作成を続ける", type="primary", disabled=blocked)
    if submitted:
        if any(mode is None for mode in goal_modes.values()):
            st.error("すべての期限について条件を選んでください。")
            return
        st.session_state.pop(plan_error_key, None)
        try:
            with st.spinner("学習計画を作成しています…"):
                result = generation_service.continue_after_goal_decision(
                    participant_id=participant_id, attempt_id=active_attempt.id,
                    goal_modes=goal_modes, now=now_jst(),
                )
            if result.succeeded:
                generation_succeeded(result)
        except Exception as exc:
            logger.warning("Plan generation resume failed (%s)", type(exc).__name__)
            record_generation_error(exc)


def render_attempt() -> None:
    if active_attempt.stage == AttemptStage.AWAITING_GOAL_DECISION:
        render_deadline_decision()
    elif active_attempt.stage == AttemptStage.SCHEDULING:
        deferred_key = f"manasuke_chat_{participant_id}_deferred_plan_attempt"
        if guide_is_active(participant_id):
            st.session_state[deferred_key] = active_attempt.id
        if st.session_state.get(deferred_key) == active_attempt.id:
            st.info("学習する日時を調整しています。")
            if not st.button("計画作成を続ける", type="primary"):
                return
        try:
            with st.spinner("学習する日時を調整しています…"):
                result = generation_service.resume_scheduling(participant_id=participant_id, attempt_id=active_attempt.id, now=now_jst())
            if result.succeeded:
                st.session_state.pop(deferred_key, None)
                generation_succeeded(result)
        except Exception as exc:
            logger.warning("Plan generation resume failed (%s)", type(exc).__name__)
            record_generation_error(exc)
    else:
        st.info("学習計画を作成しています。")


def render_missing_conditions(missing: tuple[str, ...]) -> None:
    if "targets" in missing:
        st.warning("計画の対象になる学習内容を追加してください。")
        if st.button("学習内容を追加・確認する", key="plan-setup-targets", type="primary"):
            open_settings(participant_id, "targets", current_page=PLAN_PAGE, setup=not has_plan)
    elif "mode" in missing or "availability" in missing:
        if "availability" in missing:
            st.warning("勉強できる時間帯を追加してください。")
        label = "時間設定方法を選ぶ" if "mode" in missing else "勉強できる時間を設定する"
        if st.button(label, key="plan-setup-time", type="primary"):
            open_settings(participant_id, "time", current_page=PLAN_PAGE, setup=not has_plan)


def confirm_old_study_contents() -> bool:
    unknown = [target for target in active_targets
               if target.cadence and target.cadence.pattern == StudyPattern.UNCONFIRMED]
    if not unknown:
        return False
    st.subheader("学習内容を確認しましょう")
    cadences = {}
    for target in unknown:
        with st.container(border=True):
            st.write(target.title)
            value = render_cadence(f"confirm-cadence-{participant_id}-{target.id}-", None)
            if value is not None:
                cadences[target.id] = value
    if st.button("取り組み方を保存", type="primary", disabled=len(cadences) != len(unknown)):
        try:
            StudyTargetSettingsService(db_path).confirm_cadences(
                participant_id, cadences, expected_version=version_status.current_version,
            )
        except StudyTargetSettingsConflictError as exc:
            st.warning(str(exc))
        else:
            st.session_state[f"learning-flash-{participant_id}"] = "取り組み方を保存しました"
            st.rerun()
    return True


st.set_page_config(page_title="学習計画 | Manasuke", page_icon=APP_ICON_PATH, layout="wide", initial_sidebar_state="collapsed")
participant_id = require_participant()
render_navigation(PLAN_PAGE)
db_path = get_db_path()
now = now_jst()
plan_error_key = f"plan-generation-error-{participant_id}"
flash_key = f"plan-generation-flash-{participant_id}"
created_plan_key = f"plan-created-id-{participant_id}"
setup_key = f"plan-setup-{participant_id}"
review_key = f"plan-review-{participant_id}"
time_key = editor_prefix(participant_id, "time")
estimate_key = editor_prefix(participant_id, "estimate")
if st.session_state.pop(f"plan-page-request-{participant_id}", False):
    st.session_state.pop(f"{time_key}open", None)
    st.session_state.pop(f"{estimate_key}open", None)
if st.session_state.pop(f"manasuke_learning_settings_section_{participant_id}", None) == "time":
    st.session_state[f"{time_key}open"] = True
    st.session_state.pop(f"{estimate_key}open", None)
show_flash(f"learning-flash-{participant_id}")
show_flash(flash_key)
show_flash(f"plan-clear-info-flash-{participant_id}", kind="info")
for message in st.session_state.pop(f"plan-preflight-flash-{participant_id}", ()):
    st.warning(message)
render_chat(participant_id=participant_id, db_path=db_path, current_page=PLAN_PAGE)

plan_repository = PlanRepository(db_path)
study_target_repository = StudyTargetRepository(db_path)
generation_service = PlanGenerationApplicationService(db_path=db_path, clock=now_jst)
try:
    version_status = PlanVersionStatusService(db_path).get_status(participant_id=participant_id, now=now)
    active_attempt = visible_attempt(generation_service.get_active_attempt(participant_id=participant_id), now=now)
    settings = ParticipantRepository(db_path).get_time_settings(participant_id) or ParticipantTimeSettings(None)
    active_targets = study_target_repository.list_active_by_participant(participant_id)
    availability = AvailabilityRepository(db_path)
    missing = missing_plan_setup(has_targets=bool(active_targets), mode=settings.mode, has_time=(
        settings.mode != PlanningTimeMode.DETAILED or has_available_time(
            availability.list_available_times(participant_id), availability.list_extra_available_times(participant_id), now=now,
        )
    ))
except Exception:
    logger.exception("Failed to load learning plan setup")
    st.error("学習計画を読み込めませんでした。ページを再読み込みしてください。")
    st.stop()

has_plan = bool(version_status.active_plan or version_status.future_plans)
can_review = has_plan and (active_attempt is None or active_attempt.stage == AttemptStage.AWAITING_GOAL_DECISION)
editing_time = st.session_state.get(f"{time_key}open")
estimate_selection = st.session_state.get(f"{estimate_key}selection") if st.session_state.get(f"{estimate_key}open") else None
st.title(PLAN_PAGE)
start_actions = st.container()
if editing_time:
    render_time_editor(db_path, participant_id, settings, version_status.current_version,
                       setup=bool(st.session_state.get(setup_key)) and not has_plan, can_review=can_review)
    st.stop()
if estimate_selection is not None:
    render_estimates(db_path, participant_id, estimate_selection, version_status.current_version, can_review=can_review)
    st.stop()

if (active_attempt is not None and active_attempt.stage == AttemptStage.AWAITING_GOAL_DECISION
        and active_attempt.source_planning_data_version != version_status.current_version):
    try:
        generation_service.discard_outdated_decision(participant_id=participant_id, now=now)
        active_attempt = visible_attempt(generation_service.get_active_attempt(participant_id=participant_id), now=now)
        st.info("条件が変更されました。新しい条件で計画を作成できます。")
    except Exception:
        logger.exception("Failed to close outdated deadline decision")
        st.error("前回の計画作成の状態を確認できませんでした。時間をおいて開き直してください。")

if previous_error := st.session_state.get(plan_error_key):
    if previous_error[0] == version_status.current_version or previous_error[2] == "PlanningDataChangedError":
        st.error(previous_error[1])
        if previous_error[2] in {"DeadlineSelectionInfeasibleError", "SchedulingFailedError", "AITargetCoverageError",
                                 "AIStudyWorkloadError", "AIOutputInvalidError", "AIPlacementInvalidError",
                                 "UserModifiedConflictError"} and active_attempt is None:
            improvement_links("plan-error")
    else:
        st.session_state.pop(plan_error_key, None)

if active_attempt is not None:
    render_attempt()

if version_status.next_plan is not None:
    st.info(f"次の学習計画は {format_datetime(version_status.next_plan.effective_from)} から適用されます。")
if not has_plan:
    if active_attempt is not None:
        render_clear_plan()
    elif missing:
        render_missing_conditions(missing)
    elif confirm_old_study_contents():
        pass
    else:
        st.caption(f"計画の対象 {len(active_targets)}件")
        blocked, _ = render_preflight(PlanOperationType.INITIAL)
        if st.button("計画を作成する", type="primary", key=f"plan-create-{version_status.current_version}", disabled=blocked):
            request_plan_generation(PlanOperationType.INITIAL)
        render_time_summary(db_path, participant_id, settings, version_status.current_version,
                            has_ranges=any(target.ranges for target in active_targets))
    st.stop()

if version_status.unreflected_changes:
    st.warning(UNREFLECTED_CHANGES)
with st.container(horizontal=True, gap="small"):
    if st.button(REVIEW_CHANGED_PLAN if version_status.unreflected_changes else "計画を作り直す",
                 key="review-plan", type="secondary" if st.session_state.get(created_plan_key) else "primary",
                 disabled=active_attempt is not None):
        st.session_state[review_key] = True
        st.rerun()
    render_clear_plan()
if st.session_state.get(review_key) and active_attempt is None:
    with st.container(border=True):
        if missing:
            render_missing_conditions(missing)
        elif confirm_old_study_contents():
            pass
        else:
            start_labels = {
                PlanOperationType.REPLAN_NOW: "今から（現在以降の予定を見直す）",
                PlanOperationType.REPLAN_TOMORROW: "明日から（今日の予定を残す）",
            }
            operation = st.radio("新しい計画をいつから使いますか？", tuple(start_labels), format_func=start_labels.__getitem__)
            blocked, selected = render_preflight(operation)
            confirm_key = f"confirm-review-plan-{version_status.current_version}-{version_status.latest_saved_id}"
            label = "完了を記録して計画を作り直す" if selected else "そのまま計画を作り直す"
            if st.button(label, key=confirm_key, type="primary", disabled=blocked):
                request_plan_generation(operation, selected)
        if st.button("キャンセル", key="cancel-review-plan", type="tertiary"):
            st.session_state.pop(review_key, None)
            st.rerun()

render_time_summary(db_path, participant_id, settings, version_status.current_version,
                    has_ranges=any(target.ranges for target in active_targets))

plans = [plan for plan in (version_status.active_plan, *version_status.future_plans) if plan is not None]
plan = plans[-1]


def plan_label(entry) -> str:
    if entry == version_status.active_plan:
        return "現在の学習計画"
    if len(version_status.future_plans) == 1:
        return "適用予定の学習計画"
    return f"適用予定の学習計画（{format_datetime(entry.effective_from)}から）"


if len(plans) > 1:
    by_id = {entry.id: entry for entry in plans}
    selected = st.radio("表示する計画", list(by_id), index=len(plans) - 1, horizontal=True,
                        format_func=lambda plan_id: plan_label(by_id[plan_id]), key=f"plan-view-{participant_id}-{plan.id}")
    plan = by_id[selected]
else:
    st.subheader(plan_label(plan))
if plan.source_planning_data_version != version_status.current_version:
    st.caption("変更前の計画を表示しています。")
if plan in version_status.future_plans and plan != version_status.next_plan:
    st.caption(f"表示中の計画は {format_datetime(plan.effective_from)} から適用されます。")
can_select_chat_task = plan in (version_status.active_plan, version_status.next_plan)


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
    reflection_methods = ReflectionRepository(db_path).plan_methods(participant_id, plan.id)
except sqlite3.Error:
    reflection_methods = {}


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
if st.session_state.get(created_plan_key) == plan.id:
    today = to_jst(now).date()
    has_today = plan == version_status.active_plan and bool([
        item for item in items_by_date.get(today, ())
        if not item.is_cancelled and item.study_target_id in active_target_ids
    ])
    with start_actions:
        if not has_today and plan == version_status.active_plan:
            next_day = min((day for day in items_by_date if day > today
                            and any(not item.is_cancelled and item.study_target_id in active_target_ids
                                    for item in items_by_date[day])), default=None)
            st.caption("今日の予定はありません" + (f" · 次の予定 {next_day:%m/%d}" if next_day else ""))
        if st.button("今日の勉強を始める" if has_today else "ホームに戻る", key="plan-return-home", type="primary"):
            st.session_state.pop(created_plan_key, None)
            st.switch_page(PAGE_TARGETS[HOME_PAGE])
with st.container(border=True):
    st.caption(
        "対象期間："
        f"{format_datetime(plan.effective_from)}〜"
        f"{format_datetime(plan.horizon_end)}"
    )
    if plan.time_mode == PlanningTimeMode.DETAILED:
        overview = st.columns(2)
        overview[0].metric("予定", f"{len(active_plan_items)}件")
        overview[1].metric(
            "予定時間の合計",
            f"{sum(item.planned_minutes for item in active_plan_items)}分",
        )
    else:
        st.metric("予定", f"{len(active_plan_items)}件")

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
    with st.expander("学習内容ごとの予定"):
        for target in active_targets:
            summary = summary_by_target.get(target.id)
            count = summary.count if summary else 0
            if count:
                details = "、".join(f"{day.month}/{day.day}" for day in summary.dates)
                message = f"{names[target.id]}｜予定 {count}件（{details}）"
                if target.archived_at is not None:
                    message += f"・{PAUSED_CONTENTS_LABEL}"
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
                    message += f"・{PAUSED_CONTENTS_LABEL}"
                elif plan.source_planning_data_version != version_status.current_version:
                    message += "・設定変更前の計画"
                elif work_states.get(target.id) == TargetWorkState.INVALID:
                    message += "・学習内容の確認が必要"
                else:
                    message += "・今回の予定なし"
                for future, future_summary in future_summaries:
                    scheduled = future_summary.get(target.id)
                    if scheduled and scheduled.count:
                        first = scheduled.dates[0]
                        message += f"・{format_datetime(future.effective_from)}からの計画に{scheduled.count}件（初回 {first.month}/{first.day}）"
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
        selectable = can_select_chat_task and not item.is_cancelled and target.archived_at is None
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
                        for method in dict.fromkeys(reflection_methods[entry.id] for entry in group
                                                    if entry.id in reflection_methods):
                            st.text(f"勉強の工夫　{method}")
                        if target.archived_at is not None:
                            st.caption(PAUSED_CONTENTS_LABEL)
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
