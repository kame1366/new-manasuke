from __future__ import annotations

import logging
from collections import Counter
from dataclasses import replace
from datetime import datetime, time, timedelta
from html import escape

import streamlit as st

from domain.enums import (
    Importance,
    PlanningTimeMode,
    StudyTargetKind,
    UnitType,
)
from domain.errors import DomainValidationError
from domain.models import LearningPolicy, StudyTarget, StudyTargetRange
from domain.theme_work import theme_time_goal_minutes
from domain.time_rules import JST, now_jst
from repositories.availability_repository import (
    AvailabilityConflictError,
    AvailabilityRecordNotFoundError,
    AvailabilityRepository,
    EventKind,
)
from repositories.goal_repository import GoalRepository
from repositories.learning_policy_repository import (
    LearningPolicyRepository,
)
from repositories.participant_repository import ParticipantRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.dated_availability_service import DatedAvailabilityService
from services.plan_version_status_service import PlanVersionStatusService
from services.study_target_archive_service import (
    ArchiveConflictError,
    ArchiveOperationError,
    StudyTargetArchiveService,
)
from services.study_target_settings_service import (
    DEFAULT_ESTIMATED_MINUTES_PER_UNIT,
    StudyTargetSettingsConflictError,
    StudyTargetSettingsService,
)
from services.weekly_availability_service import WeeklyAvailabilityService
from ui.chat import render_chat
from ui.formatters import (
    format_datetime,
    format_unit_type,
)
from ui.navigation import SETTINGS_PAGE, SETTINGS_TABS, render_navigation
from ui.notifications import show_flash
from ui.readiness import (
    SAVE_TIME_MODE_LABEL,
    TIME_MODE_LABELS,
    WEEKDAY_TARGET_LABEL,
    WEEKEND_TARGET_LABEL,
)
from ui.runtime import APP_ICON_PATH, get_db_path
from ui.session import require_participant

CONTINUOUS_STUDY_LABEL = "継続的に学習する"
CONTINUOUS_STUDY_HELP = (
    "予習や英単語など、繰り返し取り組む学習に使います。"
    "時間目標を達成しても、次の計画で学習を続けます。"
    "時間目標がないテーマは、チェックしなくても完了後の計画に含まれます。"
)

st.set_page_config(
    page_title="学習設定 | Manasuke",
    page_icon=APP_ICON_PATH,
    layout="wide",
    initial_sidebar_state="collapsed",
)

participant_id = require_participant()
render_navigation("学習設定")
db_path = get_db_path()

create_flash_key = f"study_target_create_{participant_id}_flash"
edit_flash_key = f"study_target_edit_{participant_id}_flash"
archive_prefix = f"archive_settings_{participant_id}"
archive_flash_key = f"{archive_prefix}_flash"
archive_pending_key = f"{archive_prefix}_pending"
archive_operation_key = f"{archive_prefix}_operation"
archive_error_key = f"{archive_prefix}_error"
time_settings_flash_key = f"planning-time-settings-flash-{participant_id}"
weekly_copied_key = f"weekly_{participant_id}_copied"
weekly_saved_key = f"weekly_{participant_id}_saved"
event_flash_key = f"dated_events_{participant_id}_flash"

if st.session_state.get(archive_flash_key):
    # Streamlit は表示中のトーストをデルタの位置で重複判定する。
    # 連続操作でも各通知を表示できるよう、操作ごとに異なる位置を使う。
    archive_flash_index_key = f"{archive_prefix}_flash_index"
    archive_flash_index = st.session_state.get(archive_flash_index_key, 0)
    archive_notifications = st.container(gap=None)
    for _ in range(archive_flash_index):
        archive_notifications.empty()
    show_flash(archive_flash_key, container=archive_notifications)
    st.session_state[archive_flash_index_key] = archive_flash_index + 1

show_flash(create_flash_key)
show_flash(edit_flash_key)
show_flash(time_settings_flash_key, message="時間設定を保存しました。")
show_flash(weekly_copied_key, message="選択した曜日に時間帯をコピーしました。")
show_flash(weekly_saved_key, message="学習可能時間を保存しました。")
show_flash(event_flash_key)


def refresh_settings_versions_after_save() -> int:
    """同一セッションの全フォームを保存確定後の版へ安全に基準更新する。"""
    version = ParticipantRepository(
        db_path
    ).get_planning_data_version(participant_id)
    if version is None:
        raise RuntimeError("参加者情報が見つかりません。")

    participant_prefix = str(participant_id)
    for key in list(st.session_state.keys()):
        if (
            participant_prefix in str(key)
            and str(key).endswith("_version")
        ):
            st.session_state[key] = version
    return version


study_target_repository = StudyTargetRepository(
    db_path
)

learning_policy_repository = (
    LearningPolicyRepository(
        db_path
    )
)

availability_repository = (
    AvailabilityRepository(
        db_path
    )
)


def minute_to_time(
    minute_of_day: int,
) -> time:
    hour = minute_of_day // 60
    minute = minute_of_day % 60

    if hour == 24:
        return time(
            23,
            59,
        )

    return time(
        hour=hour,
        minute=minute,
    )


def format_minute_of_day(
    minute_of_day: int,
) -> str:
    if minute_of_day == 1440:
        return "24:00"

    hour = minute_of_day // 60
    minute = minute_of_day % 60

    return (
        f"{hour:02d}:"
        f"{minute:02d}"
    )


WEEKDAY_LABELS = (
    "月",
    "火",
    "水",
    "木",
    "金",
    "土",
    "日",
)


st.title(
    "学習設定"
)

# =====================================================
# Plan Version Notice
# =====================================================

try:
    plan_status = PlanVersionStatusService(
        db_path
    ).get_status(
        participant_id=participant_id,
        now=now_jst(),
    )

except Exception:
    logging.getLogger(__name__).exception(
        "Failed to load plan version status"
    )
    st.error(
        "学習計画の状態を確認できませんでした。"
    )

else:
    needs_review = False

    if plan_status.active_has_changes:
        needs_review = True

        st.warning(
            "学習設定が変更されています。\n\n"
            "現在の学習計画は変更前の設定から"
            "作成されています。"
            "新しい条件で実行可能かどうかは"
            "まだ確認できていません。"
        )

    if plan_status.next_has_changes:
        needs_review = True

        st.warning(
            "これから適用される学習計画も、"
            "以前の設定から作成されています。"
        )


    if needs_review:
        st.info(
            "変更した設定は次回の計画作成・再計画で反映されます。"
            "必要に応じて学習計画ページで再計画してください。"
        )

try:
    render_chat(participant_id=participant_id, db_path=db_path, current_page=SETTINGS_PAGE)

    # 一覧を読み込む前の版を、行の操作と確認に紐づける。
    archive_list_version = ParticipantRepository(db_path).get_planning_data_version(
        participant_id
    )
    if archive_list_version is None:
        raise RuntimeError("参加者情報が見つかりません。")

    study_targets = (
        study_target_repository
        .list_by_participant(
            participant_id
        )
    )

    active_goals = GoalRepository(db_path).list_active_by_participant(participant_id)
    theme_completed = StudyResultRepository(db_path).sum_theme_actual_minutes_by_target(participant_id=participant_id)

    policies = (
        learning_policy_repository
        .list_by_participant(
            participant_id
        )
    )

    available_times = (
        availability_repository
        .list_available_times(
            participant_id
        )
    )

    busy_events = (
        availability_repository
        .list_busy_events(
            participant_id
        )
    )

    extra_available_times = (
        availability_repository
        .list_extra_available_times(
            participant_id
        )
    )
    participant_time_settings = ParticipantRepository(db_path).get_time_settings(
        participant_id
    )

except Exception:
    logging.getLogger(__name__).exception("Failed to load learning settings")
    st.session_state.pop(archive_pending_key, None)
    st.session_state.pop(archive_operation_key, None)
    st.error("学習設定を読み込めませんでした。")
    if st.button("最新の学習設定を読み込む", key=f"{archive_prefix}_retry_load"):
        st.session_state.pop(archive_error_key, None)
        st.rerun()
    st.stop()


targets_by_id = {
    target.id: target
    for target in study_targets
}

active_study_targets = [
    target
    for target in study_targets
    if target.archived_at is None
]
archived_study_targets = [
    target
    for target in study_targets
    if target.archived_at is not None
]

policies_by_target = {
    target.id: LearningPolicy.default_for_target(
        target
    )
    for target in active_study_targets
}
policies_by_target.update(
    {
        policy.study_target_id: policy
        for policy in policies
        if policy.study_target_id
        in policies_by_target
    }
)


requested_section = st.session_state.pop(
    f"manasuke_learning_settings_section_{participant_id}",
    None,
)
if requested_section is not None:
    st.session_state[f"learning-settings-tabs-{participant_id}"] = SETTINGS_TABS.get(
        requested_section, SETTINGS_TABS["targets"]
    )
default_section = st.query_params.get("section", "targets")
tab_targets, tab_time, tab_archive = st.tabs(
    list(SETTINGS_TABS.values()),
    default=SETTINGS_TABS.get(default_section, SETTINGS_TABS["targets"]),
    key=f"learning-settings-tabs-{participant_id}",
    on_change="rerun",
)

with tab_targets:
    st.caption(
        "学習する教材やテーマを登録します。"
        "学習時間は、学習できる時間や教材の残り量、目標をもとに計画時に調整します。"
    )
    # =====================================================
    # StudyTarget Creation
    # =====================================================

    target_settings_service = StudyTargetSettingsService(
        db_path
    )

    create_prefix = f"study_target_create_{participant_id}"
    revision_key = f"{create_prefix}_revision"
    version_key = f"{create_prefix}_version"

    if revision_key not in st.session_state:
        st.session_state[revision_key] = 0

    if version_key not in st.session_state:
        current_version = ParticipantRepository(
            db_path
        ).get_planning_data_version(participant_id)

        if current_version is None:
            st.error("参加者情報が見つかりません。")
            st.stop()

        st.session_state[version_key] = current_version


    def reset_target_create_draft() -> None:
        st.session_state[revision_key] += 1
        try:
            refresh_settings_versions_after_save()
        except RuntimeError:
            pass
        st.session_state.pop(version_key, None)
        st.rerun()


    with st.expander(
        "＋ 学習タスクを新規登録",
        expanded=not active_study_targets,
    ):
        st.markdown("#### 1. 何を勉強するか")
        revision = st.session_state[revision_key]
        prefix = f"{create_prefix}_{revision}"

        kind = st.radio(
            "学習タスクの種類",
            options=[
                StudyTargetKind.MATERIAL,
                StudyTargetKind.THEME,
            ],
            format_func=lambda value: (
                "教材" if value == StudyTargetKind.MATERIAL
                else "テーマ"
            ),
            horizontal=True,
            key=f"{prefix}_kind",
        )

        title = st.text_input(
            "学習タスク名",
            placeholder="例：数学Ⅰ 問題集",
            max_chars=200,
            key=f"{prefix}_title",
        )

        unit_type = None
        estimated_minutes_per_unit = None
        ranges = []

        if kind == StudyTargetKind.MATERIAL:
            st.markdown("#### 2. どこから勉強するか")

            unit_labels = {
                "PAGE": "ページ",
                "PROBLEM": "問題",
                "WORD": "単語",
                "SECTION": "セクション",
                "OTHER": "その他",
            }

            unit_type = st.selectbox(
                "学習単位",
                options=list(UnitType),
                format_func=lambda value: str(
                    unit_labels.get(
                        value.name,
                        value.value,
                    )
                ),
                key=f"{prefix}_unit_type",
            )

            col_start, col_end = st.columns(2)

            with col_start:
                base_start = st.number_input(
                    "開始位置",
                    min_value=1,
                    value=1,
                    step=1,
                    key=f"{prefix}_base_start",
                )

            with col_end:
                base_end = st.number_input(
                    "終了位置",
                    min_value=1,
                    value=100,
                    step=1,
                    key=f"{prefix}_base_end",
                )

            ranges.append((int(base_start), int(base_end)))

            advanced = st.checkbox(
                "詳細設定：複数の学習範囲を指定する",
                key=f"{prefix}_advanced",
            )

            ids_key = f"{prefix}_extra_range_ids"
            next_id_key = f"{prefix}_next_range_id"

            if ids_key not in st.session_state:
                st.session_state[ids_key] = []

            if next_id_key not in st.session_state:
                st.session_state[next_id_key] = 1

            if advanced:
                for range_id in list(st.session_state[ids_key]):
                    col1, col2, col3 = st.columns([4, 4, 2])

                    with col1:
                        extra_start = st.number_input(
                            "開始位置",
                            min_value=1,
                            value=101,
                            step=1,
                            key=f"{prefix}_extra_{range_id}_start",
                        )

                    with col2:
                        extra_end = st.number_input(
                            "終了位置",
                            min_value=1,
                            value=120,
                            step=1,
                            key=f"{prefix}_extra_{range_id}_end",
                        )

                    with col3:
                        if st.button(
                            "削除",
                            key=f"{prefix}_remove_{range_id}",
                        ):
                            st.session_state[ids_key].remove(
                                range_id
                            )
                            st.rerun()

                    ranges.append((int(extra_start), int(extra_end)))

                if st.button(
                    "＋ 学習範囲を追加",
                    key=f"{prefix}_add_range",
                ):
                    new_id = st.session_state[next_id_key]
                    st.session_state[next_id_key] += 1
                    st.session_state[ids_key].append(new_id)
                    st.rerun()

            if (
                participant_time_settings is not None
                and participant_time_settings.mode == PlanningTimeMode.DETAILED
            ):
                estimated_minutes_per_unit = float(
                    st.number_input(
                        "1単位あたりの予想所要時間（分）",
                        min_value=0.1,
                        value=DEFAULT_ESTIMATED_MINUTES_PER_UNIT,
                        step=0.5,
                        key=f"{prefix}_minutes_per_unit",
                    )
                )
            else:
                estimated_minutes_per_unit = (
                    DEFAULT_ESTIMATED_MINUTES_PER_UNIT
                )

        st.divider()

        st.markdown("#### 3. 学習メモ")

        purpose = st.text_area(
            "学習する目的",
            value="学習を継続し、理解を深めるため",
            key=f"{prefix}_purpose",
        )

        priority = st.selectbox(
            "学習の優先度",
            options=list(Importance),
            index=list(Importance).index(
                Importance.MEDIUM
            ),
            format_func=lambda value: str(
                {
                    "HIGH": "高",
                    "MEDIUM": "中",
                    "LOW": "低",
                }.get(value.name, value.value)
            ),
            key=f"{prefix}_priority",
        )

        continuation = False
        if kind == StudyTargetKind.THEME:
            continuation = st.checkbox(
                CONTINUOUS_STUDY_LABEL,
                key=f"{prefix}_continue_after_time_goal",
                help=CONTINUOUS_STUDY_HELP,
            )

        has_deadline = st.checkbox(
            "達成期限を設定する",
            key=f"{prefix}_has_deadline",
        )
        deadline_date = None
        if has_deadline:
            deadline_date = st.date_input(
                "達成期限",
                value=now_jst().date() + timedelta(days=7),
                key=f"{prefix}_deadline_date",
            )

        if st.button(
            "学習タスクを登録",
            type="primary",
            key=f"{prefix}_submit",
        ):
            try:
                validated_ranges = [
                    StudyTargetRange(
                        sequence_no=index,
                        start_position=start,
                        end_position=end,
                    )
                    for index, (start, end) in enumerate(ranges)
                ]

                target = StudyTarget(
                    id=0,
                    participant_id=participant_id,
                    kind=kind,
                    title=title.strip(),
                    unit_type=unit_type,
                    next_position=(
                        validated_ranges[0].start_position
                        if validated_ranges
                        else None
                    ),
                    estimated_minutes_per_unit=(
                        estimated_minutes_per_unit
                    ),
                    deadline_date=deadline_date,
                    ranges=validated_ranges,
                    continue_after_time_goal=continuation,
                )

                policy = LearningPolicy(
                    study_target_id=0,
                    purpose=purpose.strip(),
                    policy_priority=priority,
                )

                current_version = ParticipantRepository(
                    db_path
                ).get_planning_data_version(participant_id)
                if current_version is None:
                    raise RuntimeError(
                        "参加者情報が見つかりません。"
                    )

                new_id = (
                    target_settings_service.create_with_policy(
                        target=target,
                        policy=policy,
                        expected_version=current_version,
                    )
                )

            except (
                ValueError,
                DomainValidationError,
                StudyTargetSettingsConflictError,
            ) as exc:
                st.error(str(exc))

            except Exception:
                logging.getLogger(__name__).exception(
                    "StudyTarget creation failed"
                )
                st.error(
                    "学習タスクの登録に失敗しました。"
                    "開発ログを確認してください。"
                )

            else:
                st.session_state[create_flash_key] = (
                    f"学習タスク（ID: {new_id}）を登録しました。"
                )
                reset_target_create_draft()

        if st.button(
            "入力内容を破棄して再読み込み",
            key=f"{prefix}_reset",
        ):
            reset_target_create_draft()


    st.subheader("学習タスク")

    if not active_study_targets:
        st.info("有効な学習タスクがありません。上の登録フォームから追加できます。")

    for target in active_study_targets:
        policy = policies_by_target.get(target.id)

        with st.container(border=True):
            st.markdown(f"#### {target.title}")

            if target.kind == StudyTargetKind.MATERIAL:
                unit = format_unit_type(target.unit_type)
                overview = ["教材"]
                if target.next_position is not None:
                    overview.append(f"次に取り組む位置：{unit}{target.next_position}")
                if target.estimated_minutes_per_unit is not None:
                    overview.append(
                        f"1{unit or '単位'}あたり約"
                        f"{target.estimated_minutes_per_unit:g}分"
                    )
                st.caption("  ｜  ".join(overview))
                if target.ranges:
                    ranges_text = "、".join(
                        f"{r.start_position}〜{r.end_position}"
                        for r in sorted(target.ranges, key=lambda r: r.sequence_no)
                    )
                    st.write(f"学習範囲：{ranges_text}")
            else:
                st.caption("テーマ")
                time_goal = theme_time_goal_minutes(target, active_goals)
                if time_goal is None:
                    st.caption("継続学習")
                else:
                    completed = theme_completed.get(target.id, 0)
                    st.caption(f"学習時間：{completed}分／目標 {time_goal}分")
                    if target.continue_after_time_goal:
                        st.caption("目標達成後も学習を続けます。")
                    elif completed >= time_goal:
                        st.caption("時間目標を達成しました。学習を続ける場合は、編集から「継続的に学習する」を選んでください。")
                    else:
                        st.caption("時間目標を達成すると、このテーマの追加予定はなくなります。")

            if target.note:
                st.caption(target.note)

            st.write(f"**学ぶ目的：** {policy.purpose}")
            if target.deadline_date is not None:
                st.caption(
                    f"達成期限：{target.deadline_date:%Y/%m/%d}"
                )


with tab_targets, st.expander("✏️ 登録済みの学習タスクを編集", expanded=False):
    # =====================================================
    # StudyTarget Settings Editor
    # =====================================================

    st.subheader("登録済み学習タスクの編集")

    edit_prefix = f"study_target_edit_{participant_id}"
    edit_revision_key = f"{edit_prefix}_revision"
    edit_version_key = f"{edit_prefix}_version"

    if edit_revision_key not in st.session_state:
        st.session_state[edit_revision_key] = 0


    def reset_target_editor() -> None:
        st.session_state[edit_revision_key] += 1
        refresh_settings_versions_after_save()
        st.session_state.pop(edit_version_key, None)
        st.rerun()


    if not active_study_targets:
        st.info(
            "編集できる学習タスクがありません。"
            "先に学習タスクを登録してください。"
        )

    else:
        selected_target_id = st.selectbox(
            "編集する学習タスク",
            options=[target.id for target in active_study_targets],
            format_func=lambda target_id: (
                targets_by_id[target_id].title
            ),
            key=f"{edit_prefix}_selected_target",
        )

        selected_target = targets_by_id[selected_target_id]
        selected_policy = policies_by_target.get(
            selected_target_id
        )

        if selected_policy is None:
            st.error(
                "この学習タスクにはLearningPolicyがありません。"
                "編集を続ける前にデータを確認してください。"
            )

        else:
            if edit_version_key not in st.session_state:
                current_version = ParticipantRepository(
                    db_path
                ).get_planning_data_version(participant_id)

                if current_version is None:
                    st.error(
                        "参加者情報が見つかりません。"
                    )
                    st.stop()

                st.session_state[edit_version_key] = (
                    current_version
                )

            revision = st.session_state[edit_revision_key]
            form_prefix = (
                f"{edit_prefix}_{revision}_"
                f"{selected_target_id}"
            )

            with st.form(key=f"{form_prefix}_form"):
                st.markdown("### 基本情報")

                new_title = st.text_input(
                    "学習タスク名",
                    value=selected_target.title,
                    max_chars=200,
                    key=f"{form_prefix}_title",
                )

                new_note = st.text_area(
                    "説明・メモ",
                    value=selected_target.note or "",
                    key=f"{form_prefix}_note",
                )

                if (
                    selected_target.kind
                    == StudyTargetKind.MATERIAL
                ):
                    if (
                        participant_time_settings is not None
                        and participant_time_settings.mode
                        == PlanningTimeMode.DETAILED
                    ):
                        new_estimate = float(
                            st.number_input(
                                "1単位の予想所要時間（分）",
                                value=float(
                                    selected_target.estimated_minutes_per_unit
                                    or DEFAULT_ESTIMATED_MINUTES_PER_UNIT
                                ),
                                step=0.5,
                                format="%.2f",
                                key=f"{form_prefix}_estimate",
                            )
                        )
                    else:
                        new_estimate = (
                            selected_target.estimated_minutes_per_unit
                            or DEFAULT_ESTIMATED_MINUTES_PER_UNIT
                        )

                    st.caption(
                        "現在位置："
                        f"{selected_target.next_position}"
                        "（今回は変更できません）"
                    )

                else:
                    new_estimate = None

                st.divider()
                st.markdown("### 学習メモ")

                new_purpose = st.text_area(
                    "学習する目的",
                    value=selected_policy.purpose,
                    key=f"{form_prefix}_purpose",
                )

                priorities = list(Importance)

                new_priority = st.selectbox(
                    "学習の優先度",
                    options=priorities,
                    index=priorities.index(
                        selected_policy.policy_priority
                    ),
                    format_func=lambda value: str(
                        {
                            "HIGH": "高",
                            "MEDIUM": "中",
                            "LOW": "低",
                        }.get(value.name, value.value)
                    ),
                    key=f"{form_prefix}_priority",
                )

                new_continuation = None
                if selected_target.kind == StudyTargetKind.THEME:
                    time_goal = theme_time_goal_minutes(selected_target, active_goals)
                    if time_goal is not None:
                        st.caption(f"学習時間：{theme_completed.get(selected_target.id, 0)}分／目標 {time_goal}分")
                    new_continuation = st.checkbox(
                        CONTINUOUS_STUDY_LABEL,
                        value=selected_target.continue_after_time_goal,
                        key=f"{form_prefix}_continue_after_time_goal",
                        help=CONTINUOUS_STUDY_HELP,
                    )

                new_has_deadline = st.checkbox(
                    "達成期限を設定する",
                    value=selected_target.deadline_date is not None,
                    key=f"{form_prefix}_has_deadline",
                    help="いつまでに取り組みたいかを設定します。計画を立てる際の目安になります。"
                    if selected_target.kind == StudyTargetKind.THEME else None,
                )
                new_deadline_date = None
                if new_has_deadline:
                    new_deadline_date = st.date_input(
                        "達成期限",
                        value=(
                            selected_target.deadline_date
                            or now_jst().date() + timedelta(days=7)
                        ),
                        key=f"{form_prefix}_deadline_date",
                    )

                submitted = st.form_submit_button(
                    "変更を保存",
                    type="primary",
                )

            if submitted:
                try:
                    updated_policy = replace(
                        selected_policy,
                        purpose=new_purpose.strip(),
                        policy_priority=new_priority,
                    )

                    target_settings_service.update_settings(
                        participant_id=participant_id,
                        study_target_id=selected_target_id,
                        title=new_title,
                        note=new_note,
                        deadline_date=new_deadline_date,
                        estimated_minutes_per_unit=new_estimate,
                        policy=updated_policy,
                        continue_after_time_goal=new_continuation,
                        expected_version=st.session_state[
                            edit_version_key
                        ],
                    )

                except (
                    ValueError,
                    DomainValidationError,
                    StudyTargetSettingsConflictError,
                ) as exc:
                    st.error(str(exc))

                except Exception:
                    logging.getLogger(__name__).exception(
                        "StudyTarget update failed"
                    )
                    st.error(
                        "学習タスクの編集に失敗しました。"
                        "開発ログを確認してください。"
                    )

                else:
                    st.session_state[edit_flash_key] = (
                        "学習タスクと学習方針を更新しました。"
                    )
                    reset_target_editor()

            if st.button(
                "変更を破棄して最新情報を読み込む",
                key=f"{edit_prefix}_reload",
            ):
                reset_target_editor()



with tab_archive:
    st.html("""
        <style>
        @media (max-width: 480px) {
            .st-key-archive-confirmation-actions {
                max-width: calc(100% - 8rem);
            }
        }
        </style>
        """)
    archive_service = StudyTargetArchiveService(db_path)
    archive_state_key = f"{archive_prefix}_state"

    def clear_archive_confirmation() -> None:
        st.session_state.pop(archive_pending_key, None)

    def open_archive_confirmation(target_id: int, version: int) -> None:
        st.session_state[archive_pending_key] = (target_id, version)

    def queue_archive_operation(target: StudyTarget, version: int, restore: bool) -> None:
        # コールバックには操作ボタンを表示した時点の対象と版が渡される。
        if restore or st.session_state.get(archive_pending_key) == (target.id, version):
            st.session_state[archive_operation_key] = (target, version, restore)

    def reload_archive_settings() -> None:
        clear_archive_confirmation()
        st.session_state.pop(archive_operation_key, None)
        st.session_state.pop(archive_error_key, None)

    operation = st.session_state.pop(archive_operation_key, None)
    if operation is not None:
        target, expected_version, restore = operation
        clear_archive_confirmation()
        try:
            if restore:
                archive_service.restore_study_target(
                    participant_id=participant_id,
                    study_target_id=target.id,
                    expected_version=expected_version,
                )
            else:
                archive_service.archive_study_target(
                    participant_id=participant_id,
                    study_target_id=target.id,
                    expected_version=expected_version,
                )
        except (ArchiveConflictError, ArchiveOperationError, ValueError) as exc:
            st.session_state[archive_error_key] = str(exc)
        except Exception:
            logging.getLogger(__name__).exception("Archive operation failed")
            st.session_state[archive_error_key] = "アーカイブ・復元処理に失敗しました。"
        else:
            action = "復元" if restore else "アーカイブ"
            st.session_state[archive_flash_key] = f"{target.title}を{action}しました。"
            try:
                refresh_settings_versions_after_save()
            except Exception:
                logging.getLogger(__name__).exception("Failed to refresh settings versions")
                st.session_state[archive_error_key] = "最新の学習設定を読み込めませんでした。"
            st.rerun()

    state_labels = {
        "active": f"学習中 {len(active_study_targets)}件",
        "archived": f"アーカイブ済み {len(archived_study_targets)}件",
    }
    archive_state = st.segmented_control(
        "学習タスクの状態",
        options=list(state_labels),
        format_func=state_labels.__getitem__,
        default=(
            "active" if active_study_targets or not archived_study_targets else "archived"
        ),
        required=True,
        key=archive_state_key,
        on_change=clear_archive_confirmation,
        label_visibility="collapsed",
        wrap=True,
    )
    showing_archived = archive_state == "archived"
    visible_targets = archived_study_targets if showing_archived else active_study_targets

    pending = st.session_state.get(archive_pending_key)
    if pending is not None and (
        pending[1] != archive_list_version
        or pending[0] not in {target.id for target in active_study_targets}
    ):
        clear_archive_confirmation()
        pending = None
        st.session_state[archive_error_key] = (
            "学習設定が別の操作で更新されました。最新の設定を読み込んでください。"
        )

    archive_error = st.session_state.get(archive_error_key)
    if archive_error:
        st.error(archive_error)
        st.button(
            "最新の学習設定を読み込む",
            key=f"{archive_prefix}_reload",
            on_click=reload_archive_settings,
        )

    if showing_archived:
        st.caption(
            "復元したタスクは次回の計画作成・再計画で対象になります。"
            "関連目標の状態は維持されます。"
        )
    if not visible_targets:
        st.info(
            "アーカイブ済みのタスクはありません。"
            if showing_archived else "学習中のタスクはありません。"
        )

    title_counts = Counter(target.title for target in visible_targets)
    for target in visible_targets:
        row_key = f"{archive_prefix}_target_{target.id}"
        confirming = pending is not None and pending[0] == target.id and not showing_archived
        with st.container(border=True, key=row_key, gap="xsmall"):
            details, actions = st.columns([4, 1], vertical_alignment="center")
            with details, st.container(gap="xxsmall"):
                st.html(
                    f'<strong style="overflow-wrap: anywhere">{escape(target.title)}</strong>'
                )
                metadata = ["教材" if target.kind == StudyTargetKind.MATERIAL else "テーマ"]
                if target.deadline_date is not None:
                    metadata.append(f"達成期限：{target.deadline_date:%Y/%m/%d}")
                if title_counts[target.title] > 1:
                    metadata.append(f"ID: {target.id}")
                st.caption(" ｜ ".join(metadata))
            with actions:
                if showing_archived:
                    st.button(
                        "復元",
                        key=f"{row_key}_restore",
                        on_click=queue_archive_operation,
                        args=(target, archive_list_version, True),
                        disabled=bool(archive_error),
                        width="content",
                    )
                elif not confirming:
                    st.button(
                        "アーカイブ",
                        key=f"{row_key}_archive",
                        on_click=open_archive_confirmation,
                        args=(target.id, archive_list_version),
                        disabled=bool(archive_error),
                        width="content",
                    )
            if confirming:
                st.caption(
                    "次回の計画作成・再計画の対象から外れます。学習記録は残ります。"
                    "関連する有効な目標がある場合は、一緒にアーカイブされます。"
                )
                with st.container(
                    horizontal=True, wrap=True, key="archive-confirmation-actions"
                ):
                    st.button(
                        "アーカイブする",
                        key=f"{row_key}_confirm",
                        type="primary",
                        on_click=queue_archive_operation,
                        args=(target, pending[1], False),
                        disabled=bool(archive_error),
                    )
                    st.button(
                        "取り消す",
                        key=f"{row_key}_cancel",
                        on_click=clear_archive_confirmation,
                    )


with tab_time:
    st.subheader("計画で時間をどう扱うか")
    current_time_mode = (
        participant_time_settings.mode
        if participant_time_settings is not None
        else None
    )
    selected_time_mode = current_time_mode
    if not active_study_targets:
        st.info("先に学習タスクを登録してください。")
    else:
        time_mode_options = list(PlanningTimeMode)
        selected_time_mode = st.radio(
            "時間設定モード",
            options=time_mode_options,
            index=(
                time_mode_options.index(current_time_mode)
                if current_time_mode is not None
                else None
            ),
            format_func=TIME_MODE_LABELS.__getitem__,
            key=f"planning-time-mode-{participant_id}",
        )
        st.caption(
            "次の計画作成・更新から反映されます。"
        )
        daily_target_minutes: int | None = None
        weekend_target_minutes: int | None = None
        if selected_time_mode == PlanningTimeMode.DAILY_TARGET:
            previous_daily_target = (
                participant_time_settings.daily_target_minutes
                if participant_time_settings is not None
                else None
            )
            previous_weekend_target = (
                participant_time_settings.weekend_target_minutes
                if participant_time_settings is not None
                else None
            )
            weekday_col, weekend_col = st.columns(2)
            daily_target_minutes = int(
                weekday_col.number_input(
                    WEEKDAY_TARGET_LABEL,
                    min_value=5,
                    value=previous_daily_target or 60,
                    step=5,
                    key=f"planning-daily-target-{participant_id}",
                )
            )
            weekend_target_minutes = int(
                weekend_col.number_input(
                    WEEKEND_TARGET_LABEL,
                    min_value=5,
                    value=previous_weekend_target or previous_daily_target or 60,
                    step=5,
                    key=f"planning-weekend-target-{participant_id}",
                )
            )

        if selected_time_mode is None:
            st.warning("計画を作る前に時間設定モードを選んでください。")
        elif st.button(
            SAVE_TIME_MODE_LABEL,
            type="primary",
            key=f"save-planning-time-mode-{participant_id}",
        ):
            try:
                ParticipantRepository(db_path).save_time_settings(
                    participant_id=participant_id,
                    mode=selected_time_mode,
                    daily_target_minutes=daily_target_minutes,
                    weekend_target_minutes=weekend_target_minutes,
                )
                refresh_settings_versions_after_save()
            except (ValueError, DomainValidationError) as exc:
                st.error(str(exc))
            except Exception:
                logging.getLogger(__name__).exception(
                    "Planning time settings save failed"
                )
                st.error("時間設定を保存できませんでした。")
            else:
                st.session_state[time_settings_flash_key] = True
                st.session_state[f"manasuke_learning_settings_section_{participant_id}"] = "time"
                st.rerun()

    if (
        selected_time_mode != PlanningTimeMode.DETAILED
        or current_time_mode != PlanningTimeMode.DETAILED
    ):
        st.stop()

    st.divider()

    # =====================================================
    # Weekly Availability Editor
    # =====================================================

    st.subheader("毎週の学習時間")
    st.caption(
        "毎週繰り返す時間帯と、特定の日だけの追加・不可時間を分けて設定します。"
        "ここで設定するのは学習できる時間であり、実際の予定時間ではありません。"
    )

    weekly_by_day = {
        weekday: sorted(
            (item for item in available_times if item.weekday == weekday),
            key=lambda item: item.start_minute_of_day,
        )
        for weekday in range(7)
    }
    weekly_service = WeeklyAvailabilityService(db_path)

    # Streamlit Session Stateを参加者単位で管理する
    prefix = f"weekly_{participant_id}"
    draft_key = f"{prefix}_draft"
    version_key = f"{prefix}_version"
    uid_key = f"{prefix}_next_uid"


    def new_slot_id() -> int:
        st.session_state[uid_key] = (
            st.session_state.get(uid_key, 0) + 1
        )
        return st.session_state[uid_key]


    # 初回だけDBの設定を編集用データへコピー
    if draft_key not in st.session_state:
        version = ParticipantRepository(
            db_path
        ).get_planning_data_version(participant_id)

        if version is None:
            st.error("参加者情報が見つかりません。")
            st.stop()

        draft = {day: [] for day in range(7)}

        for item in available_times:
            draft[item.weekday].append({
                "id": new_slot_id(),
                "start": format_minute_of_day(
                    item.start_minute_of_day
                ),
                "end": format_minute_of_day(
                    item.end_minute_of_day
                ),
            })

        st.session_state[draft_key] = draft
        st.session_state[version_key] = version


    def sync_draft_from_widget_state() -> None:
        """Widget Stateからドラフトへ最新値を反映する。"""

        for current_day in range(7):
            for slot in st.session_state[draft_key][current_day]:
                start_key = f"{prefix}_start_{slot['id']}"
                end_key = f"{prefix}_end_{slot['id']}"

                if start_key in st.session_state:
                    slot["start"] = st.session_state[start_key]
                if end_key in st.session_state:
                    slot["end"] = st.session_state[end_key]


    # ボタン操作時のon_change競合を避け、すべての操作で
    # 最新のselectbox値をドラフトに反映する。
    sync_draft_from_widget_state()


    # 5分単位の時刻選択肢
    START_TIMES = [
        f"{minute // 60:02d}:{minute % 60:02d}"
        for minute in range(0, 1440, 5)
    ]

    END_TIMES = START_TIMES + ["24:00"]

    overview_column, editor_column = st.columns(
        [1, 1.6],
        gap="large",
    )

    with overview_column, st.container(border=True):
        st.markdown("**曜日ごとの時間帯**")

        for weekday, slots_for_day in weekly_by_day.items():
            slot_text = (
                "、".join(
                    f"{format_minute_of_day(slot.start_minute_of_day)}〜"
                    f"{format_minute_of_day(slot.end_minute_of_day)}"
                    for slot in slots_for_day
                )
                if slots_for_day
                else "未設定"
            )
            st.markdown(
                f"**{WEEKDAY_LABELS[weekday]}曜日**　{slot_text}"
            )

    with editor_column:
        day = st.selectbox(
            "編集する曜日",
            options=list(range(7)),
            format_func=lambda value: WEEKDAY_LABELS[value],
            key=f"{prefix}_selected_day",
        )

        st.markdown(
            f"**{WEEKDAY_LABELS[day]}曜日の時間帯**"
        )

        slots = st.session_state[draft_key][day]

        if not slots:
            st.info("この曜日に時間帯はありません。")

        for slot in slots:
            col_start, col_end, col_delete = st.columns(
                [4, 4, 1]
            )

            start_key = f"{prefix}_start_{slot['id']}"
            end_key = f"{prefix}_end_{slot['id']}"

            with col_start:
                st.selectbox(
                    "開始",
                    options=START_TIMES,
                    index=START_TIMES.index(slot["start"]),
                    key=start_key,
                )

            with col_end:
                st.selectbox(
                    "終了",
                    options=END_TIMES,
                    index=END_TIMES.index(slot["end"]),
                    key=end_key,
                )

            with col_delete:
                st.write("")
                st.write("")

                if st.button(
                    "削除",
                    key=f"{prefix}_delete_{slot['id']}",
                ):
                    st.session_state[draft_key][day] = [
                        item
                        for item in slots
                        if item["id"] != slot["id"]
                    ]
                    st.rerun()

        if st.button(
            "＋ 時間帯を追加",
            key=f"{prefix}_add",
        ):
            st.session_state[draft_key][day].append({
                "id": new_slot_id(),
                "start": "18:00",
                "end": "19:00",
            })
            st.rerun()

        copy_column, save_column = st.columns(2)

        with copy_column:
            st.markdown("**他の曜日へコピー**")

            copy_targets = st.multiselect(
                "コピー先の曜日",
                options=[
                    value for value in range(7)
                    if value != day
                ],
                format_func=lambda value: WEEKDAY_LABELS[value],
                key=f"{prefix}_copy_to_{day}",
            )
            if copy_targets:
                st.caption(
                    "選択した曜日の現在の時間帯を置き換えてコピーします。"
                )

            if st.button(
                "選択した曜日にコピー",
                disabled=not copy_targets,
                key=f"{prefix}_copy",
            ):
                source_slots = st.session_state[draft_key][day]

                for target_day in copy_targets:
                    st.session_state[draft_key][target_day] = [
                        {
                            "id": new_slot_id(),
                            "start": slot["start"],
                            "end": slot["end"],
                        }
                        for slot in source_slots
                    ]

                st.session_state[weekly_copied_key] = True
                st.rerun()

        with save_column:
            st.markdown("**変更の保存**")

            if st.button(
                "変更を保存",
                type="primary",
                key=f"{prefix}_save",
            ):
                weekly_slots = {
                    current_day: [
                        (slot["start"], slot["end"])
                        for slot in st.session_state[draft_key][current_day]
                    ]
                    for current_day in range(7)
                }

                try:
                    weekly_service.save(
                        participant_id=participant_id,
                        weekly_slots=weekly_slots,
                        expected_version=st.session_state[version_key],
                    )

                    # 保存成功後、DBの正規化済みデータを再読込
                    refresh_settings_versions_after_save()
                    st.session_state.pop(draft_key, None)
                    st.session_state[weekly_saved_key] = True
                    st.rerun()

                except AvailabilityConflictError as exc:
                    st.error(str(exc))

                except ValueError as exc:
                    st.error(str(exc))

                except Exception:
                    logging.getLogger(__name__).exception(
                        "Weekly availability save failed"
                    )
                    st.error(
                        "設定の保存に失敗しました。"
                        "開発ログを確認してください。"
                    )

            if st.button(
                "変更を破棄して再読み込み",
                key=f"{prefix}_reload",
            ):
                st.session_state.pop(draft_key, None)
                st.rerun()

    st.divider()


    # =====================================================
    # BusyEvent / ExtraAvailableTime Editor
    # =====================================================

    dated_service = DatedAvailabilityService(db_path)

    event_prefix = f"dated_events_{participant_id}"
    event_version_key = f"{event_prefix}_version"
    event_revision_key = f"{event_prefix}_revision"

    if event_revision_key not in st.session_state:
        st.session_state[event_revision_key] = 0

    if event_version_key not in st.session_state:
        version = ParticipantRepository(
            db_path
        ).get_planning_data_version(participant_id)

        if version is None:
            st.error("参加者情報が見つかりません。")
            st.stop()

        st.session_state[event_version_key] = version


    def refresh_dated_editor(message: str | None = None):
        # 古いフォームのWidget Stateを使い回さない
        st.session_state[event_revision_key] += 1
        refresh_settings_versions_after_save()
        st.session_state.pop(event_version_key, None)

        if message is not None:
            st.session_state[event_flash_key] = message

        st.rerun()


    def render_datetime_fields(
        *,
        key_prefix: str,
        default_start: datetime,
        default_end: datetime,
        default_note: str = "",
    ):
        start_local = default_start.astimezone(JST)
        end_local = default_end.astimezone(JST)

        col_start, col_end = st.columns(2)

        with col_start:
            st.markdown("**開始日時**")

            start_date = st.date_input(
                "開始日",
                value=start_local.date(),
                key=f"{key_prefix}_start_date",
            )

            start_time = st.time_input(
                "開始時刻",
                value=start_local.time().replace(tzinfo=None),
                step=300,
                key=f"{key_prefix}_start_time",
            )

        with col_end:
            st.markdown("**終了日時**")

            end_date = st.date_input(
                "終了日",
                value=end_local.date(),
                key=f"{key_prefix}_end_date",
            )

            end_time = st.time_input(
                "終了時刻",
                value=end_local.time().replace(tzinfo=None),
                step=300,
                key=f"{key_prefix}_end_time",
            )

        note = st.text_input(
            "予定名・メモ（任意）",
            value=default_note,
            max_chars=500,
            key=f"{key_prefix}_note",
        )

        return (
            datetime.combine(
                start_date, start_time, tzinfo=JST
            ),
            datetime.combine(
                end_date, end_time, tzinfo=JST
            ),
            note,
        )


    def execute_dated_action(action, success_message: str):
        try:
            action()

        except AvailabilityConflictError as exc:
            st.error(str(exc))
            st.info(
                "ほかの設定が更新されています。"
                "下の再読み込みボタンを押してください。"
            )

        except (ValueError, AvailabilityRecordNotFoundError) as exc:
            st.error(str(exc))

        except Exception:
            logging.getLogger(__name__).exception(
                "Dated availability operation failed"
            )
            st.error(
                "予定の保存・削除に失敗しました。"
                "開発ログを確認してください。"
            )

        else:
            refresh_dated_editor(success_message)


    def render_dated_event_section():
        event_kinds: tuple[EventKind, ...] = ("busy", "extra")
        records = [
            (kind, record)
            for kind in event_kinds
            for record in dated_service.list_events(
                participant_id=participant_id,
                kind=kind,
            )
        ]
        records.sort(
            key=lambda item: (
                item[1].start_at,
                item[1].id,
                item[0],
            )
        )
        revision = st.session_state[event_revision_key]

        st.subheader("日付ごとの時間調整")

        with st.expander(
            "＋ 時間を登録",
            expanded=False,
        ):
            with st.form(
                key=f"{event_prefix}_{revision}_add"
            ):
                selected_kind = st.radio(
                    "登録する時間",
                    options=(
                        "学習できる時間",
                        "学習しない時間",
                    ),
                    horizontal=True,
                    key=f"{event_prefix}_{revision}_kind",
                )

                default_day = (
                    now_jst().date() + timedelta(days=1)
                )

                default_start = datetime.combine(
                    default_day,
                    time(18, 0),
                    tzinfo=JST,
                )

                default_end = datetime.combine(
                    default_day,
                    time(19, 0),
                    tzinfo=JST,
                )

                start_at, end_at, note = render_datetime_fields(
                    key_prefix=(
                        f"{event_prefix}_{revision}_new"
                    ),
                    default_start=default_start,
                    default_end=default_end,
                )

                submitted = st.form_submit_button(
                    "時間を登録",
                    type="primary",
                )

            if submitted:
                kind: EventKind = (
                    "extra"
                    if selected_kind == "学習できる時間"
                    else "busy"
                )
                execute_dated_action(
                    lambda: dated_service.save(
                        participant_id=participant_id,
                        kind=kind,
                        event_id=None,
                        start_at=start_at,
                        end_at=end_at,
                        note=note,
                        expected_version=st.session_state[
                            event_version_key
                        ],
                    ),
                    "時間を登録しました。",
                )

        st.markdown("**登録済みの時間**")

        if not records:
            st.info("日付指定の時間はありません。")

        for kind, record in records:
            label = record.note or "名称なし"
            kind_label = (
                "学習する"
                if kind == "extra"
                else "学習しない"
            )

            heading = (
                f"{kind_label}｜{label}："
                f"{format_datetime(record.start_at)}"
                " 〜 "
                f"{format_datetime(record.end_at)}"
            )

            with st.expander(heading):
                with st.form(
                    key=(
                        f"{event_prefix}_{revision}_"
                        f"{kind}_edit_{record.id}"
                    )
                ):
                    start_at, end_at, note = (
                        render_datetime_fields(
                            key_prefix=(
                                f"{event_prefix}_{revision}_"
                                f"{kind}_{record.id}"
                            ),
                            default_start=record.start_at,
                            default_end=record.end_at,
                            default_note=record.note or "",
                        )
                    )

                    confirm_delete = st.checkbox(
                        "この予定の削除を確認しました",
                        key=(
                            f"{event_prefix}_{revision}_"
                            f"{kind}_{record.id}_confirm"
                        ),
                    )

                    col_save, col_delete = st.columns(2)

                    with col_save:
                        save_clicked = st.form_submit_button(
                            "変更を保存",
                            type="primary",
                        )

                    with col_delete:
                        delete_clicked = st.form_submit_button(
                            "予定を削除",
                        )

                if save_clicked:
                    execute_dated_action(
                        lambda: dated_service.save(
                            participant_id=participant_id,
                            kind=kind,
                            event_id=record.id,
                            start_at=start_at,
                            end_at=end_at,
                            note=note,
                            expected_version=st.session_state[
                                event_version_key
                            ],
                        ),
                        "予定を更新しました。",
                    )

                elif delete_clicked:
                    if not confirm_delete:
                        st.error(
                            "削除する場合は確認欄に"
                            "チェックを入れてください。"
                        )
                    else:
                        execute_dated_action(
                            lambda: dated_service.delete(
                                participant_id=participant_id,
                                kind=kind,
                                event_id=record.id,
                                expected_version=st.session_state[
                                    event_version_key
                                ],
                            ),
                            "予定を削除しました。",
                        )


    # =====================================================
    # Render sections
    # =====================================================

    render_dated_event_section()

    st.divider()

    if st.button(
        "予定の最新情報を再読み込み",
        key=f"{event_prefix}_reload",
    ):
        refresh_dated_editor()
