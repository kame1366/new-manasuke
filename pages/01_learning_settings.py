from __future__ import annotations

import logging
from dataclasses import replace
from html import escape

import streamlit as st

from domain.enums import (
    AttemptStage,
    Importance,
    PlanningTimeMode,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    DEFAULT_ESTIMATED_MINUTES_PER_UNIT,
    LearningPolicy,
    StudyTarget,
    StudyTargetRange,
)
from domain.theme_work import theme_remaining_minutes, theme_time_goal_minutes
from domain.study_cadence import StudyFrequency, StudyPattern
from domain.time_rules import now_jst
from planning.target_coverage import TargetWorkState, target_work_state
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.learning_policy_repository import LearningPolicyRepository
from repositories.participant_repository import ParticipantRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from services.study_target_archive_service import (
    ArchiveConflictError,
    ArchiveOperationError,
    StudyTargetArchiveService,
)
from services.study_target_settings_service import (
    StudyTargetSettingsConflictError,
    StudyTargetSettingsService,
)
from ui.chat import open_contents_consultation, render_chat
from ui.content_drafts import ADD_CONTENT, CONSULT_CONTENT, KIND_LABELS, SAVE_CONTENT, ContentDraft
from ui.formatters import format_unit_type
from ui.learning_editor import (
    CONFLICT_MESSAGE,
    DRAFT_NOTICE,
    close_editor,
    editor_prefix,
    finish_save,
    mark_draft,
    render_cadence,
    FREQUENCY_LABELS,
    WEEKDAYS,
    save_actions,
)
from ui.navigation import (
    CONTENTS_PAGE,
    PAUSED_CONTENTS_LABEL,
    open_plan,
    open_settings,
    render_navigation,
)
from ui.notifications import show_flash
from ui.readiness import has_available_time, visible_attempt
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import require_participant

logger = logging.getLogger(__name__)
RANGE_UNIT_LABELS = {
    UnitType.PAGE: "ページ",
    UnitType.PROBLEM: "問題番号",
    UnitType.WORD: "単語番号",
    UnitType.SECTION: "セクション番号",
    UnitType.OTHER: "項目番号",
}
PRIORITY_LABELS = {
    Importance.HIGH: "高い",
    Importance.MEDIUM: "通常",
    Importance.LOW: "低い",
}
CONTENTS_SCOPES = {"targets": "一覧", "archive": PAUSED_CONTENTS_LABEL}


def display_ranges(target: StudyTarget) -> str:
    return "、".join(
        f"{r.start_position}〜{r.end_position}{format_unit_type(target.unit_type)}"
        for r in target.ranges
    )


def start_editor(operation: str, target_id: int | None = None) -> None:
    close_editor(prefix)
    st.session_state[f"{prefix}selection"] = (operation, target_id, version)
    st.rerun()


def ranges_editor(
    target: StudyTarget | None,
    *,
    prefix: str,
    draft: ContentDraft | None = None,
) -> tuple[UnitType | None, list[StudyTargetRange], list[str]]:
    units = list(UnitType)
    initial_unit = target.unit_type if target else draft.unit if draft else None
    unit = st.selectbox(
        "何で範囲を指定しますか？",
        units,
        format_func=RANGE_UNIT_LABELS.__getitem__,
        index=units.index(initial_unit) if initial_unit is not None else None,
        placeholder="単位を選ぶ",
        key=f"{prefix}unit",
        persist_state="session",
    )
    if unit is None:
        return None, [], ["範囲の単位を選んでください。"]
    label = RANGE_UNIT_LABELS[unit]
    existing = target.ranges if target else []
    rows_key = f"{prefix}range-rows"
    counter_key = f"{prefix}next-range-row"
    if rows_key not in st.session_state:
        st.session_state[rows_key] = list(range(max(1, len(existing))))
        st.session_state[counter_key] = max(1, len(existing))
    row_ids = st.session_state[rows_key]
    ranges = []
    errors: list[str] = []
    previous_end = 0
    st.markdown("**勉強する範囲**")
    for sequence, row in enumerate(row_ids):
        original = existing[row] if row < len(existing) else None
        left, right = st.columns(2)
        start = left.number_input(
            f"開始{label}",
            min_value=1,
            value=original.start_position if original else max(1, draft.span[0]) if draft and draft.span and row == 0 else None,
            placeholder="例 20",
            key=f"{prefix}range-start-{row}",
            persist_state="session",
        )
        end = right.number_input(
            f"終了{label}",
            min_value=1,
            value=original.end_position if original else max(1, draft.span[1]) if draft and draft.span and row == 0 else None,
            placeholder="例 50",
            key=f"{prefix}range-end-{row}",
            persist_state="session",
        )
        error = None
        if start is None or end is None:
            error = f"開始{label}と終了{label}を入力してください。"
        elif start > end:
            error = f"終了{label}は開始{label}以上にしてください。"
        elif start <= previous_end:
            error = "範囲は重ならないよう、小さい番号から順に指定してください。"
        else:
            ranges.append(StudyTargetRange(sequence, start, end))
            previous_end = end
        if error:
            errors.append(error)
            if st.session_state.get(f"{prefix}show-errors"):
                st.error(error)
        if len(row_ids) > 1 and st.button(
            f"範囲{sequence + 1}を削除", key=f"{prefix}remove-{row}", type="tertiary"
        ):
            row_ids.remove(row)
            st.rerun()
    if st.button("別の範囲を追加", icon=":material/add:", key=f"{prefix}add-range"):
        row_ids.append(st.session_state[counter_key])
        st.session_state[counter_key] += 1
        st.rerun()
    return unit, ranges, errors


def render_target_editor(
    target: StudyTarget | None, expected_version: int, can_review: bool, draft: ContentDraft | None = None,
) -> None:
    stale = version != expected_version
    st.title("学習内容を編集" if target else ADD_CONTENT)
    if target is None and draft is None:
        st.button(CONSULT_CONTENT, key=f"{prefix}consult", type="tertiary",
                  on_click=open_contents_consultation, args=(participant_id,))
    if stale:
        st.warning(CONFLICT_MESSAGE)
    st.html("""
        <style>
        .st-key-study-content-form [data-testid="stWidgetLabel"] p,
        .st-key-study-content-form [data-testid="stRadioOption"] p,
        .st-key-study-content-form [data-testid="stExpander"] summary p {
            font-size: 1.0625rem;
        }
        </style>
    """)
    with st.container(key="study-content-form", gap=20):
        title = st.text_input(
            "何を勉強しますか？",
            placeholder="例：数学の問題集",
            value=target.title if target else draft.title if draft else "",
            max_chars=200,
            key=f"{prefix}title",
            persist_state="session",
        ).strip()
        kind = (
            target.kind
            if target
            else st.radio(
                "勉強する範囲を指定しますか？",
                list(KIND_LABELS),
                index=list(KIND_LABELS).index(draft.kind) if draft and draft.kind else None,
                format_func=KIND_LABELS.__getitem__,
                key=f"{prefix}kind",
                persist_state="session",
                captions=["例 問題集の20〜50ページ", ""],
            )
        )
        if st.session_state.get(f"{prefix}show-errors") and not title:
            st.error("勉強する内容の名前を入力してください。")
        raise_range_errors = st.session_state.get(f"{prefix}show-errors")
        if raise_range_errors and kind is None:
            st.error("範囲を指定するか選んでください。")

        unit, ranges, range_errors = None, [], []
        if kind == StudyTargetKind.MATERIAL:
            can_edit = target is None or target_service.can_edit_ranges(
                participant_id, target.id
            )
            if can_edit:
                unit, ranges, range_errors = ranges_editor(target, prefix=prefix, draft=draft)
                if raise_range_errors and unit is None:
                    st.error(range_errors[0])
            else:
                st.write(f"勉強する範囲　{display_ranges(target)}")
                st.caption(
                    "この範囲には進捗や計画・目標があります。別の範囲は学習内容として追加できます。"
                )
        if target and target.kind == StudyTargetKind.THEME:
            st.caption(
                "範囲の指定なし",
                help="登録時の指定方法は記録との対応に使います。範囲を指定する場合は学習内容を追加してください。",
            )
        legacy_theme = (
            target is not None and target.kind == StudyTargetKind.THEME and target.cadence is None
        )
        needs_cadence = kind == StudyTargetKind.THEME and not legacy_theme
        cadence = render_cadence(prefix, target.cadence if target else None,
                                 show_errors=bool(raise_range_errors)) if needs_cadence else None
        deadline_slot = st.container()
        base_policy = policies.get(target.id) if target else None
        if base_policy is None:
            base_policy = LearningPolicy(
                target.id if target else 0, draft.purpose if draft else "", Importance.MEDIUM
            )
        continuation = None
        if (
            target
            and target.kind == StudyTargetKind.THEME
            and theme_time_goal_minutes(target, goals) is not None
        ):
            continuation = st.radio(
                "目標を達成した後は？",
                [False, True],
                index=int(target.continue_after_time_goal),
                format_func=lambda value: (
                    "引き続き勉強する" if value else "この勉強を終了する"
                ),
                key=f"{prefix}continuation",
                persist_state="session",
            )
        with st.expander("詳細設定"), st.container(gap=20):
            if kind == StudyTargetKind.MATERIAL and not (
                target and any(goal.study_target_id == target.id for goal in goals)
            ):
                cadence = render_cadence(prefix, target.cadence if target else None,
                                         show_errors=bool(raise_range_errors), ranged=True)
            purpose = st.text_area(
                "学習目的（任意）",
                value=base_policy.purpose,
                key=f"{prefix}purpose",
                persist_state="session",
            ).strip()
            priority = st.selectbox(
                "優先度",
                list(PRIORITY_LABELS),
                index=list(PRIORITY_LABELS).index(base_policy.policy_priority),
                format_func=PRIORITY_LABELS.__getitem__,
                key=f"{prefix}priority",
                persist_state="session",
            )
            note = None
            if target:
                note = (
                    st.text_area(
                        "メモ（任意）",
                        value=target.note or "",
                        key=f"{prefix}note",
                        persist_state="session",
                    ).strip()
                    or None
                )
        repeating = cadence is not None and cadence.pattern == StudyPattern.REPEAT
        deadline = deadline_slot.date_input(
            "いつまで計画に入れますか？（任意）" if repeating else "いつまでに終わらせたいですか？（任意）",
            value=target.deadline_date if target else draft.deadline if draft else None,
            key=f"{prefix}deadline", persist_state="session", format="YYYY/MM/DD",
            min_value=None, max_value=None, help="期限を解除するには日付欄を空にしてください。",
        )

    if stale:
        if st.button("変更を破棄して最新の内容を開く", key=f"{prefix}reload"):
            start_editor("edit" if target else "add", target.id if target else None)
        if st.button("キャンセル（変更を破棄）", key=f"{prefix}cancel"):
            close_editor(prefix)
            st.rerun()
        return

    policy = replace(base_policy, purpose=purpose, policy_priority=priority)
    range_update = (
        (unit, ranges)
        if target
        and unit is not None
        and (unit != target.unit_type or ranges != target.ranges)
        else None
    )
    if target and target.kind == StudyTargetKind.MATERIAL and target.cadence is None and (
        cadence is not None and cadence.pattern == StudyPattern.FINISH
    ):
        cadence = None
    affects_plan = target is None or (
        deadline != target.deadline_date or policy != base_policy
        or range_update is not None
        or (cadence is not None and cadence != target.cadence)
        or (
            continuation is not None and continuation != target.continue_after_time_goal
        )
    )
    changed = affects_plan or (title, note) != (target.title, target.note)
    mark_draft(
        prefix,
        bool(title or kind or deadline or purpose or priority != Importance.MEDIUM)
        if target is None
        else changed,
    )
    action = save_actions(
        key=prefix,
        can_review=can_review and affects_plan,
        save_label="変更を保存" if target else SAVE_CONTENT,
        only_label="設定だけ保存する" if target else "追加するだけ",
        review_label="保存して計画を作り直す" if target else "追加して計画を作り直す",
    )
    if action is None:
        if st.session_state.get(f"{prefix}dirty"):
            st.caption(DRAFT_NOTICE)
        return
    if action == "cancel" or not changed:
        close_editor(prefix)
        st.rerun()
    if not title or kind is None or range_errors or (needs_cadence and cadence is None) or (
        kind == StudyTargetKind.MATERIAL and st.session_state.get(f"{prefix}repeat-range") and cadence is None
    ):
        st.session_state[f"{prefix}show-errors"] = True
        st.rerun()
    try:
        if target:
            target_service.update_settings(
                participant_id=participant_id,
                study_target_id=target.id,
                title=title,
                note=note,
                deadline_date=deadline,
                estimated_minutes_per_unit=target.estimated_minutes_per_unit,
                policy=policy,
                expected_version=expected_version,
                continue_after_time_goal=continuation,
                range_update=range_update,
                cadence=cadence,
            )
        else:
            target_service.create_with_policy(
                target=new_target(title, kind, unit, ranges, deadline, cadence),
                policy=policy,
                expected_version=expected_version,
            )
    except StudyTargetSettingsConflictError:
        st.error(CONFLICT_MESSAGE)
    except ValueError as exc:
        st.error(f"変更を保存できませんでした。{exc}")
    except Exception:
        logger.exception("Could not save study content")
        st.error("変更を保存できませんでした。時間をおいてもう一度お試しください。")
    else:
        finish_save(
            participant_id,
            prefix,
            action=action,
            current_page=CONTENTS_PAGE,
            message="変更を保存しました" if target else "学習内容を追加しました",
        )


def new_target(title, kind, unit, ranges, deadline, cadence):
    return StudyTarget(
        id=0, participant_id=participant_id, kind=kind, title=title,
        unit_type=unit, next_position=ranges[0].start_position if ranges else None, ranges=ranges,
        deadline_date=deadline, cadence=cadence, use_auto_estimate=bool(ranges),
        estimated_minutes_per_unit=DEFAULT_ESTIMATED_MINUTES_PER_UNIT if ranges else None,
    )


def render_content_batch(drafts: tuple[ContentDraft, ...], expected_version: int) -> None:
    st.title("追加する学習内容を確認")
    entries = []
    selected = 0
    for index, draft in enumerate(drafts):
        key = f"{prefix}batch-{index}-"
        with st.container(border=True, gap="small"):
            excluded = st.checkbox(f"{draft.title}を除外", key=f"{key}exclude", persist_state="session")
            if excluded:
                continue
            selected += 1
            title = st.text_input("学習内容", value=draft.title, max_chars=200,
                                  key=f"{key}title", persist_state="session").strip()
            kind = st.radio("範囲", tuple(KIND_LABELS), format_func=KIND_LABELS.__getitem__,
                            index=list(KIND_LABELS).index(draft.kind) if draft.kind else None,
                            key=f"{key}kind", persist_state="session")
            unit, ranges, errors, cadence = None, [], [], None
            if kind == StudyTargetKind.MATERIAL:
                unit, ranges, errors = ranges_editor(None, prefix=key, draft=draft)
                with st.expander("詳細設定"):
                    cadence = render_cadence(key, None, ranged=True)
            elif kind == StudyTargetKind.THEME:
                cadence = render_cadence(key, None)
            purpose = st.text_input("学習目的", value=draft.purpose, key=f"{key}purpose",
                                    persist_state="session") if draft.purpose else ""
            deadline = st.date_input("期限", value=draft.deadline, key=f"{key}deadline",
                                     persist_state="session") if draft.deadline else None
            if title and kind is not None and cadence is not None and not errors:
                entries.append((new_target(title, kind, unit, ranges, deadline, cadence),
                                LearningPolicy(0, purpose, Importance.MEDIUM)))
    mark_draft(prefix, True)
    if expected_version != version:
        st.warning(CONFLICT_MESSAGE)
        if st.button("最新の状態で確認を続ける", key=f"{prefix}batch-reload"):
            st.session_state[f"{prefix}selection"] = ("batch", None, version)
            st.rerun()
    elif st.button(f"{selected}件の学習内容を登録する", key=f"{prefix}batch-save", type="primary",
                   disabled=not selected or len(entries) != selected):
        try:
            ids = target_service.create_batch(entries, expected_version=expected_version)
        except (StudyTargetSettingsConflictError, ValueError) as exc:
            st.warning(str(exc))
        except Exception:
            logger.warning("Could not save study content batch")
            st.error("学習内容を保存できませんでした。もう一度お試しください。")
        else:
            st.session_state[f"plan-setup-{participant_id}"] = not has_plan
            finish_save(participant_id, prefix, action="save", current_page=CONTENTS_PAGE,
                        message=f"{len(ids)}件の学習内容を追加しました")
    if st.button("キャンセル（変更を破棄）", key=f"{prefix}batch-cancel", type="tertiary"):
        close_editor(prefix)
        st.rerun()


def render_target_operation(
    target: StudyTarget, expected_version: int, can_review: bool
) -> None:
    restore = target.archived_at is not None
    action_label = "再開" if restore else "休止"
    st.title(f"学習を{action_label}")
    st.html(f'<strong style="overflow-wrap:anywhere">{escape(target.title)}</strong>')
    if restore:
        if any(
            goal.study_target_id == target.id and goal.archived_at is not None
            for goal in all_goals
        ):
            st.caption("休止中の目標は計画に含まれません。")
    else:
        st.write(
            "今日の予定と次の計画から外れます。学習記録は残ります。"
        )
        if any(goal.study_target_id == target.id for goal in goals):
            st.caption("関連する目標も休止します。")
    if expected_version != version:
        st.warning(CONFLICT_MESSAGE)
        if st.button("一覧に戻る", key=f"{prefix}reload"):
            close_editor(prefix)
            st.rerun()
        return
    action = save_actions(
        key=prefix,
        can_review=can_review,
        save_label=f"{action_label}する",
        only_label=f"{action_label}のみ",
        review_label=f"{action_label}して計画を見直す",
        cancel_label="キャンセル",
    )
    if action == "cancel":
        close_editor(prefix)
        st.rerun()
    if action is None:
        return
    archive = StudyTargetArchiveService(db_path)
    try:
        operation = (
            archive.restore_study_target if restore else archive.archive_study_target
        )
        operation(
            participant_id=participant_id,
            study_target_id=target.id,
            expected_version=expected_version,
        )
    except ArchiveConflictError:
        st.error(CONFLICT_MESSAGE)
    except ArchiveOperationError:
        st.error("変更を保存できませんでした。最新の内容を開き直してください。")
    except Exception:
        logger.exception("Could not change study target scope")
        st.error("変更を保存できませんでした。時間をおいてもう一度お試しください。")
    else:
        finish_save(
            participant_id,
            prefix,
            action=action,
            current_page=CONTENTS_PAGE,
            message=f"{target.title}を{action_label}しました",
        )


st.set_page_config(
    page_title=f"{CONTENTS_PAGE} | Manasuke",
    page_icon=APP_ICON_PATH,
    layout="wide",
    initial_sidebar_state="collapsed",
)
participant_id = require_participant()
request_key = f"manasuke_learning_settings_section_{participant_id}"
section = st.session_state.pop(request_key, None) or st.query_params.get("section")
if "section" in st.query_params:
    del st.query_params["section"]
if section == "time":
    open_settings(participant_id, "time", current_page=CONTENTS_PAGE)
render_navigation(CONTENTS_PAGE)
db_path = get_db_path()
render_chat(participant_id=participant_id, db_path=db_path, current_page=CONTENTS_PAGE)
show_flash(f"learning-flash-{participant_id}")

prefix = editor_prefix(participant_id, "content")
list_key = f"contents-scope-{participant_id}"
if section in CONTENTS_SCOPES:
    st.session_state[list_key] = section

now = now_jst()
try:
    status = PlanVersionStatusService(db_path).get_status(
        participant_id=participant_id, now=now
    )
    version = status.current_version
    targets = StudyTargetRepository(db_path).list_by_participant(participant_id)
    all_goals = GoalRepository(db_path).list_by_participant(participant_id)
    goals = [goal for goal in all_goals if goal.archived_at is None]
    policies = {
        policy.study_target_id: policy
        for policy in LearningPolicyRepository(db_path).list_by_participant(
            participant_id
        )
    }
    completed = StudyResultRepository(db_path).sum_theme_actual_minutes_by_target(
        participant_id=participant_id
    )
    attempt = visible_attempt(
        PlanGenerationApplicationService(db_path=db_path).get_active_attempt(
            participant_id=participant_id
        ),
        now=now,
    )
except Exception:
    logger.exception("Could not load study content")
    st.error("学習内容を読み込めませんでした。")
    if st.button("再読み込み", key="contents-reload"):
        st.rerun()
    st.stop()

has_plan = bool(status.active_plan or status.future_plans)
can_review = has_plan and (
    attempt is None or attempt.stage == AttemptStage.AWAITING_GOAL_DECISION
)
setup = st.session_state.get(f"plan-setup-{participant_id}") and not has_plan
active = [target for target in targets if target.archived_at is None]
archived = [target for target in targets if target.archived_at is not None]
target_service = StudyTargetSettingsService(db_path)
if drafts := st.session_state.pop(f"manasuke-content-drafts-{participant_id}", ()):
    dirty = st.session_state.get(f"{prefix}dirty")
    if dirty:
        st.session_state[f"{prefix}incoming"] = drafts
    else:
        close_editor(prefix)
        st.session_state[f"{prefix}drafts"] = drafts
        st.session_state[f"{prefix}selection"] = ("batch" if len(drafts) > 1 else "add", None, version)
if incoming := st.session_state.get(f"{prefix}incoming"):
    st.warning("入力中の学習内容があります。")
    if st.button("下書きを破棄して候補を開く", key="load-new-content-drafts"):
        close_editor(prefix)
        st.session_state[f"manasuke-content-drafts-{participant_id}"] = incoming
        st.rerun()
selection = st.session_state.get(f"{prefix}selection")
if selection:
    operation, target_id, expected_version = selection
    target = next((target for target in targets if target.id == target_id), None)
    drafts = st.session_state.get(f"{prefix}drafts", ())
    if operation == "batch" and drafts:
        render_content_batch(drafts, expected_version)
    elif operation == "add" or (
        operation == "edit" and target is not None and target.archived_at is None
    ):
        render_target_editor(target, expected_version, can_review, drafts[0] if drafts else None)
    elif (
        operation in ("exclude", "restore")
        and target is not None
        and (target.archived_at is not None) == (operation == "restore")
    ):
        render_target_operation(target, expected_version, can_review)
    else:
        st.warning("学習内容が他の操作で変更されました。")
        if st.button("一覧に戻る"):
            close_editor(prefix)
            st.rerun()
    st.stop()

showing_archived = st.session_state.get(list_key) == "archive"
with st.container(
    horizontal=True,
    horizontal_alignment="distribute",
    vertical_alignment="center",
    gap="small",
):
    st.title(CONTENTS_PAGE, width="content")
    if (active or showing_archived) and st.button(
        "追加", icon=":material/add:", key="contents-add", type="primary"
    ):
        start_editor("add")

scope = st.segmented_control(
    "学習内容の表示",
    tuple(CONTENTS_SCOPES),
    format_func=CONTENTS_SCOPES.__getitem__,
    required=True,
    label_visibility="collapsed",
    wrap=True,
    key=list_key,
    persist_state="session",
)
showing_archived = scope == "archive"
if not showing_archived and status.unreflected_changes:
    from ui.readiness import UNREFLECTED_CHANGES, REVIEW_CHANGED_PLAN

    st.warning(UNREFLECTED_CHANGES)
    if st.button(REVIEW_CHANGED_PLAN, key="contents-review-plan", disabled=not can_review):
        open_plan(participant_id, current_page=CONTENTS_PAGE, review=True)
if setup and active and not showing_archived:
    settings = ParticipantRepository(db_path).get_time_settings(participant_id)
    mode = settings.mode if settings else None
    ready = mode is not None
    if mode == PlanningTimeMode.DETAILED:
        availability = AvailabilityRepository(db_path)
        ready = has_available_time(
            availability.list_available_times(participant_id),
            availability.list_extra_available_times(participant_id),
            now=now,
        )
    next_label = "次へ：計画の作成" if ready else "次へ：勉強できる時間"
    if st.button(next_label, key="contents-next", type="primary"):
        if ready:
            open_plan(participant_id, current_page=CONTENTS_PAGE)
        open_settings(participant_id, "time", current_page=CONTENTS_PAGE)

if showing_archived and not archived:
    st.info("休止中の学習内容はありません")
elif not showing_archived and not active:
    st.info("まだ学習内容がありません")
    if st.button(ADD_CONTENT, key="contents-empty-add", type="primary"):
        start_editor("add")
    st.button(CONSULT_CONTENT, key="contents-consult", on_click=open_contents_consultation, args=(participant_id,))

for item in archived if showing_archived else active:
    with st.container(border=True, gap="xsmall"):
        with st.container(
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
            gap="small",
        ):
            st.html(
                f'<strong style="overflow-wrap:anywhere">{escape(item.title)}</strong>',
                width="content",
            )
            with st.container(horizontal=True, gap="xsmall", width="content"):
                if showing_archived:
                    if st.button("再開", key=f"content-restore-{item.id}"):
                        start_editor("restore", item.id)
                else:
                    if st.button(
                        "編集",
                        key=f"content-edit-{item.id}",
                        help=f"{item.title}を編集",
                    ):
                        start_editor("edit", item.id)
                    if st.button(
                        "休止",
                        key=f"content-exclude-{item.id}",
                        type="tertiary",
                    ):
                        start_editor("exclude", item.id)
                    if item.kind == StudyTargetKind.THEME and item.cadence and item.cadence.pattern == StudyPattern.FINISH:
                        finished = item.completed_at is not None
                        with st.popover("完了を取り消す" if finished else "学習を終了"):
                            pending = target_service.pending_completion_items(participant_id, item.id, now) if not finished else ()
                            if pending:
                                st.caption(f"未記録の予定{len(pending)}件を取り消します。")
                            if st.button("未完了に戻す" if finished else "学習内容を完了する", key=f"finish-content-{item.id}"):
                                try:
                                    target_service.set_finished(participant_id, item.id, now=now, expected_pending=pending,
                                                                finished=not finished)
                                except (ValueError, StudyTargetSettingsConflictError) as exc:
                                    st.warning(str(exc))
                                else:
                                    st.session_state[f"learning-flash-{participant_id}"] = (
                                        "未完了に戻しました" if finished else "学習内容を完了しました"
                                    )
                                    st.rerun()
        details = []
        if item.ranges:
            details.append(display_ranges(item))
        if item.deadline_date is not None:
            details.append(f"期限 {item.deadline_date:%Y/%m/%d}")
        if not showing_archived:
            state = target_work_state(item, goals, completed)
            if state == TargetWorkState.COMPLETED:
                details.append("完了")
            elif item.cadence is not None and (
                item.kind == StudyTargetKind.THEME or item.cadence.pattern == StudyPattern.REPEAT
            ):
                if item.cadence.pattern == StudyPattern.REPEAT:
                    frequency = item.cadence.frequency
                    if frequency == StudyFrequency.WEEKLY:
                        details.append(f"週{item.cadence.count}回")
                    elif frequency == StudyFrequency.WEEKDAYS:
                        details.append("・".join(f"{WEEKDAYS[day]}曜" for day in item.cadence.weekdays))
                    else:
                        details.append(FREQUENCY_LABELS[frequency])
                elif item.cadence.pattern == StudyPattern.FINISH:
                    details.append(f"{item.cadence.count}回を目安" if item.cadence.count else "終わるまで")
            elif item.kind == StudyTargetKind.THEME:
                if (
                    theme_remaining_minutes(item, goals, completed.get(item.id, 0))
                    is None
                ):
                    details.append("継続学習")
                else:
                    details.append(
                        f"{completed.get(item.id, 0)}分／目標{theme_time_goal_minutes(item, goals)}分"
                    )
            elif (
                (next_position := item.next_unfinished_position()) is not None
                and item.ranges
                and next_position != item.ranges[0].start_position
            ):
                details.append(
                    f"次は {next_position}{format_unit_type(item.unit_type)}"
                )
        if details:
            st.caption(" · ".join(details))
