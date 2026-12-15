from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, time, timedelta

import streamlit as st

from domain.enums import (
    Importance,
    PlanningTimeMode,
    StudyTargetKind,
    UnitType,
)
from domain.errors import DomainValidationError
from domain.models import LearningPolicy, StudyTarget, StudyTargetRange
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
from ui.navigation import render_navigation
from ui.runtime import get_db_path
from ui.session import require_participant

st.set_page_config(
    page_title="学習設定 | Manasuke",
    page_icon="⚙️",
    layout="wide",
    initial_sidebar_state="auto",
)

render_navigation("学習設定")

participant_id = require_participant()
db_path = get_db_path()
render_chat(participant_id=participant_id, db_path=db_path)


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

goal_repository = GoalRepository(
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

    if (
        plan_status.active_plan is None
        and plan_status.next_plan is None
    ):
        st.info(
            "現在適用中、または適用予定の"
            "学習計画はありません。"
            "設定が終わったら計画を作成できます。"
        )

    if needs_review:
        st.info(
            "変更した設定を反映するには、"
            "学習計画ページで再計画してください。"
        )

try:
    study_targets = (
        study_target_repository
        .list_by_participant(
            participant_id
        )
    )

    goals = (
        goal_repository
        .list_by_participant(
            participant_id
        )
    )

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

except Exception:
    st.error(
        "学習設定を読み込めませんでした。"
    )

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
participant_time_settings = ParticipantRepository(
    db_path
).get_time_settings(participant_id)

archived_study_targets = [
    target
    for target in study_targets
    if target.archived_at is not None
]

active_goals = [
    goal
    for goal in goals
    if (
        goal.archived_at is None
        and goal.study_target_id in targets_by_id
        and targets_by_id[
            goal.study_target_id
        ].archived_at is None
    )
]

archived_goals = [
    goal
    for goal in goals
    if goal.archived_at is not None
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


section_tabs = {
    "targets": "学習対象",
    "time": "学習できる時間",
    "archive": "アーカイブ・復元",
}
requested_section = st.session_state.pop(
    f"manasuke_learning_settings_section_{participant_id}",
    None,
)
if requested_section is None:
    requested_section = st.query_params.get("section", "targets")
tab_targets, tab_time, tab_archive = st.tabs(
    list(section_tabs.values()),
    default=section_tabs.get(requested_section, section_tabs["targets"]),
    key=f"learning-settings-tabs-{participant_id}",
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
    flash_key = f"{create_prefix}_flash"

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


    flash = st.session_state.pop(flash_key, None)
    if flash:
        st.success(flash)


    with st.expander(
        "＋ 学習対象を新規登録",
        expanded=not active_study_targets,
    ):
        st.markdown("#### 1. 何を勉強するか")
        revision = st.session_state[revision_key]
        prefix = f"{create_prefix}_{revision}"

        kind = st.radio(
            "学習対象の種類",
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
            "学習対象名",
            placeholder="例：数学Ⅰ 問題集",
            max_chars=200,
            key=f"{prefix}_title",
        )

        note = st.text_area(
            "説明・メモ（任意）",
            key=f"{prefix}_note",
        )

        unit_type = None
        next_position = None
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

            next_position = int(
                st.number_input(
                    "現在位置（次に取り組む単位）",
                    min_value=1,
                    value=1,
                    step=1,
                    key=f"{prefix}_next_position",
                )
            )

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
            "学習対象を登録",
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
                    next_position=next_position,
                    estimated_minutes_per_unit=(
                        estimated_minutes_per_unit
                    ),
                    note=note.strip() or None,
                    deadline_date=deadline_date,
                    ranges=validated_ranges,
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
                    "学習対象の登録に失敗しました。"
                    "開発ログを確認してください。"
                )

            else:
                st.session_state[flash_key] = (
                    f"学習対象（ID: {new_id}）を登録しました。"
                )
                reset_target_create_draft()

        if st.button(
            "入力内容を破棄して再読み込み",
            key=f"{prefix}_reset",
        ):
            reset_target_create_draft()


    st.subheader("学習対象")

    if not active_study_targets:
        st.info("有効な学習対象がありません。上の登録フォームから追加できます。")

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

            if target.note:
                st.caption(target.note)

            st.write(f"**学ぶ目的：** {policy.purpose}")
            if target.deadline_date is not None:
                st.caption(
                    f"達成期限：{target.deadline_date:%Y/%m/%d}"
                )


with tab_targets, st.expander("✏️ 登録済みの学習対象を編集", expanded=False):
    # =====================================================
    # StudyTarget Settings Editor
    # =====================================================

    st.subheader("登録済み学習対象の編集")

    edit_prefix = f"study_target_edit_{participant_id}"
    edit_revision_key = f"{edit_prefix}_revision"
    edit_version_key = f"{edit_prefix}_version"
    edit_flash_key = f"{edit_prefix}_flash"

    if edit_revision_key not in st.session_state:
        st.session_state[edit_revision_key] = 0


    def reset_target_editor() -> None:
        st.session_state[edit_revision_key] += 1
        refresh_settings_versions_after_save()
        st.session_state.pop(edit_version_key, None)
        st.rerun()


    edit_flash = st.session_state.pop(
        edit_flash_key,
        None,
    )

    if edit_flash:
        st.success(edit_flash)

    if not active_study_targets:
        st.info(
            "編集できる学習対象がありません。"
            "先に学習対象を登録してください。"
        )

    else:
        selected_target_id = st.selectbox(
            "編集する学習対象",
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
                "この学習対象にはLearningPolicyがありません。"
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
                    "学習対象名",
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

                new_has_deadline = st.checkbox(
                    "達成期限を設定する",
                    value=selected_target.deadline_date is not None,
                    key=f"{form_prefix}_has_deadline",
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
                        "学習対象の編集に失敗しました。"
                        "開発ログを確認してください。"
                    )

                else:
                    st.session_state[edit_flash_key] = (
                        "学習対象と学習方針を更新しました。"
                    )
                    reset_target_editor()

            if st.button(
                "変更を破棄して最新情報を読み込む",
                key=f"{edit_prefix}_reload",
            ):
                reset_target_editor()



with tab_archive:
    # =====================================================
    # StudyTarget / Goal Archive Editor
    # =====================================================

    archive_service = StudyTargetArchiveService(db_path)

    archive_prefix = f"archive_settings_{participant_id}"
    archive_version_key = f"{archive_prefix}_version"
    archive_revision_key = f"{archive_prefix}_revision"
    archive_flash_key = f"{archive_prefix}_flash"

    if archive_revision_key not in st.session_state:
        st.session_state[archive_revision_key] = 0

    if archive_version_key not in st.session_state:
        current_version = ParticipantRepository(
            db_path
        ).get_planning_data_version(participant_id)

        if current_version is None:
            st.error("参加者情報が見つかりません。")
            st.stop()

        st.session_state[archive_version_key] = current_version


    def reset_archive_editor(
        message: str | None = None,
    ) -> None:
        st.session_state[archive_revision_key] += 1
        refresh_settings_versions_after_save()
        st.session_state.pop(archive_version_key, None)

        if message:
            st.session_state[archive_flash_key] = message

        st.rerun()


    def run_archive_operation(
        operation,
        success_message,
    ) -> None:
        try:
            result = operation()

        except (
            ArchiveConflictError,
            ArchiveOperationError,
            ValueError,
        ) as exc:
            st.error(str(exc))

        except Exception:
            logging.getLogger(__name__).exception(
                "Archive operation failed"
            )
            st.error(
                "アーカイブ・復元処理に失敗しました。"
                "開発ログを確認してください。"
            )

        else:
            reset_archive_editor(
                success_message(result)
            )


    def render_archive_form(
        *,
        action_key: str,
        title: str,
        options: list[int],
        format_option,
        confirm_label: str,
        submit_label: str,
        operation,
        success_message,
    ) -> None:
        st.markdown(f"**{title}**")

        if not options:
            st.caption("対象となるデータはありません。")
            return

        revision = st.session_state[archive_revision_key]
        form_prefix = (
            f"{archive_prefix}_{revision}_{action_key}"
        )

        with st.form(key=f"{form_prefix}_form"):
            selected_id = st.selectbox(
                "対象を選択",
                options=options,
                format_func=format_option,
                key=f"{form_prefix}_selected",
            )

            confirmed = st.checkbox(
                confirm_label,
                key=f"{form_prefix}_confirmed",
            )

            submitted = st.form_submit_button(
                submit_label,
            )

        if submitted:
            if not confirmed:
                st.error(
                    "操作内容を確認し、チェックを"
                    "入れてください。"
                )
            else:
                run_archive_operation(
                    operation=lambda: operation(
                        selected_id,
                        st.session_state[archive_version_key],
                    ),
                    success_message=success_message,
                )


    flash = st.session_state.pop(
        archive_flash_key,
        None,
    )

    if flash:
        st.success(flash)

    st.subheader("アーカイブ・復元")

    st.info(
        "アーカイブしても、"
        "過去の学習計画や学習実績は削除されません。"
    )

    with st.expander("アーカイブ・復元の管理"):
        target_tab, goal_tab = st.tabs(
            ["学習対象", "目標"]
        )

        # =============================================
        # StudyTarget
        # =============================================

        with target_tab:
            st.markdown("### 学習対象の管理")

            render_archive_form(
                action_key="archive_target",
                title="学習対象をアーカイブ",
                options=[
                    target.id
                    for target in active_study_targets
                ],
                format_option=lambda target_id: (
                    targets_by_id[target_id].title
                    + "（関連する有効目標："
                    + str(
                        sum(
                            goal.study_target_id == target_id
                            for goal in active_goals
                        )
                    )
                    + "件）"
                ),
                confirm_label=(
                    "関連する有効なGoalも同時に"
                    "アーカイブされることを確認しました"
                ),
                submit_label="学習対象をアーカイブ",
                operation=lambda target_id, version: (
                    archive_service.archive_study_target(
                        participant_id=participant_id,
                        study_target_id=target_id,
                        expected_version=version,
                    )
                ),
                success_message=lambda count: (
                    "学習対象をアーカイブしました。"
                    f"関連するGoal：{count}件"
                ),
            )

            st.divider()

            render_archive_form(
                action_key="restore_target",
                title="学習対象を復元",
                options=[
                    target.id
                    for target in archived_study_targets
                ],
                format_option=lambda target_id: (
                    targets_by_id[target_id].title
                ),
                confirm_label=(
                    "Goalは自動復元されないことを"
                    "確認しました"
                ),
                submit_label="学習対象を復元",
                operation=lambda target_id, version: (
                    archive_service.restore_study_target(
                        participant_id=participant_id,
                        study_target_id=target_id,
                        expected_version=version,
                    )
                ),
                success_message=lambda _: (
                    "学習対象を復元しました。"
                    "必要なGoalは別途復元してください。"
                ),
            )

        # =============================================
        # Goal
        # =============================================

        with goal_tab:
            st.markdown("### 目標の管理")

            goals_by_id = {
                goal.id: goal
                for goal in goals
            }

            render_archive_form(
                action_key="archive_goal",
                title="目標をアーカイブ",
                options=[
                    goal.id
                    for goal in active_goals
                ],
                format_option=lambda goal_id: (
                    goals_by_id[goal_id].title
                ),
                confirm_label=(
                    "この目標を今後の計画から"
                    "除外することを確認しました"
                ),
                submit_label="目標をアーカイブ",
                operation=lambda goal_id, version: (
                    archive_service.archive_goal(
                        participant_id=participant_id,
                        goal_id=goal_id,
                        expected_version=version,
                    )
                ),
                success_message=lambda _: (
                    "目標をアーカイブしました。"
                ),
            )

            st.divider()

            restorable_goals = [
                goal
                for goal in archived_goals
                if (
                    goal.study_target_id in targets_by_id
                    and targets_by_id[
                        goal.study_target_id
                    ].archived_at is None
                )
            ]

            blocked_goal_count = (
                len(archived_goals)
                - len(restorable_goals)
            )

            if blocked_goal_count:
                st.info(
                    f"{blocked_goal_count}件の目標は、"
                    "学習対象がアーカイブ中のため"
                    "復元できません。"
                    "先に学習対象を復元してください。"
                )

            render_archive_form(
                action_key="restore_goal",
                title="目標を復元",
                options=[
                    goal.id
                    for goal in restorable_goals
                ],
                format_option=lambda goal_id: (
                    goals_by_id[goal_id].title
                ),
                confirm_label=(
                    "この目標を再び有効にすることを"
                    "確認しました"
                ),
                submit_label="目標を復元",
                operation=lambda goal_id, version: (
                    archive_service.restore_goal(
                        participant_id=participant_id,
                        goal_id=goal_id,
                        expected_version=version,
                    )
                ),
                success_message=lambda _: (
                    "目標を復元しました。"
                ),
            )

    if st.button(
        "アーカイブ情報を再読み込み",
        key=f"{archive_prefix}_reload",
    ):
        reset_archive_editor()


with tab_time:
    st.subheader("計画で時間をどう扱うか")
    if not active_study_targets:
        st.info("先に学習対象を登録してください。")
    else:
        time_mode_options = list(PlanningTimeMode)
        current_time_mode = (
            participant_time_settings.mode
            if participant_time_settings is not None
            else None
        )
        selected_time_mode = st.radio(
            "時間設定モード",
            options=time_mode_options,
            index=(
                time_mode_options.index(current_time_mode)
                if current_time_mode is not None
                else None
            ),
            format_func=lambda value: {
                PlanningTimeMode.DETAILED: "ちゃんと時間を設定する",
                PlanningTimeMode.DAILY_TARGET: "1日何時間勉強するかだけ指定する",
                PlanningTimeMode.UNSPECIFIED: "時間について何も聞かない",
            }[value],
            key=f"planning-time-mode-{participant_id}",
        )
        st.caption(
            "参加者に共通して適用されます。保存した変更は、次の計画作成・更新から反映されます。"
        )
        if selected_time_mode == PlanningTimeMode.DETAILED:
            st.write("曜日・日付ごとの利用可能時間を使って、時刻つきで計画します。")
        elif selected_time_mode == PlanningTimeMode.DAILY_TARGET:
            previous_daily_target = (
                participant_time_settings.daily_target_minutes
                if participant_time_settings is not None
                else None
            )
            daily_target_minutes = int(
                st.number_input(
                    "全科目を合わせた1日の学習目安（分）",
                    min_value=5,
                    value=previous_daily_target or 60,
                    step=5,
                    key=f"planning-daily-target-{participant_id}",
                )
            )
            st.write("日ごとの教材量を配分し、必要な場合だけ目安超過を表示します。")
        elif selected_time_mode == PlanningTimeMode.UNSPECIFIED:
            daily_target_minutes = None
            st.write("時間枠や日次目安を使わず、締切と学習量から日ごとに配分します。")
        else:
            daily_target_minutes = None

        if selected_time_mode is None:
            daily_target_minutes = None
            st.warning("計画を作る前に時間設定モードを選んでください。")
        elif st.button(
            "時間設定を保存",
            type="primary",
            key=f"save-planning-time-mode-{participant_id}",
        ):
            try:
                ParticipantRepository(db_path).save_time_settings(
                    participant_id=participant_id,
                    mode=selected_time_mode,
                    daily_target_minutes=(
                        daily_target_minutes
                        if selected_time_mode == PlanningTimeMode.DAILY_TARGET
                        else None
                    ),
                )
                refresh_settings_versions_after_save()
                st.success("時間設定を保存しました。")
                st.rerun()
            except (ValueError, DomainValidationError) as exc:
                st.error(str(exc))
            except Exception:
                logging.getLogger(__name__).exception(
                    "Planning time settings save failed"
                )
                st.error("時間設定を保存できませんでした。")

    if participant_time_settings is None:
        st.info("時間帯入力は詳細モードを選んで保存すると表示されます。")
        st.stop()
    if participant_time_settings.mode != PlanningTimeMode.DETAILED:
        st.info(
            "保存済みの曜日・日付別時間帯は保持されています。"
            "詳細モードを選ぶと再び編集できます。"
        )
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

                st.session_state[f"{prefix}_copied"] = True
                st.rerun()

            if st.session_state.pop(f"{prefix}_copied", False):
                st.success("選択した曜日に時間帯をコピーしました。")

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
                    st.session_state[f"{prefix}_saved"] = True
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

            if st.session_state.pop(f"{prefix}_saved", False):
                st.success("学習可能時間を保存しました。")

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
    event_flash_key = f"{event_prefix}_flash"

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

    flash = st.session_state.pop(event_flash_key, None)
    if flash:
        st.success(flash)

    render_dated_event_section()

    st.divider()

    if st.button(
        "予定の最新情報を再読み込み",
        key=f"{event_prefix}_reload",
    ):
        refresh_dated_editor()