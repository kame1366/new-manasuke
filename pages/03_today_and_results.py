from __future__ import annotations

import logging

import streamlit as st

from domain.enums import (
    StudyResultStatus,
    StudyTargetKind,
)
from domain.time_rules import (
    now_jst,
    to_jst,
)
from repositories.plan_repository import (
    PlanRepository,
)
from repositories.study_result_repository import (
    StudyResultRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.plan_version_status_service import PlanVersionStatusService
from services.study_result_service import (
    StudyResultService,
)
from ui.formatters import (
    format_datetime,
    format_plan_item_work,
    format_time,
)
from ui.messages import (
    user_message_for_exception,
)
from ui.navigation import render_navigation
from ui.runtime import get_db_path
from ui.session import require_participant

logger = logging.getLogger(__name__)


st.set_page_config(
    page_title="今日の学習・実績 | Manasuke",
    page_icon="✅",
    layout="wide",
)

render_navigation("今日の学習・記録")

participant_id = require_participant()
db_path = get_db_path()
now = now_jst()
today = now.date()


plan_repository = PlanRepository(
    db_path
)

study_target_repository = (
    StudyTargetRepository(
        db_path
    )
)

result_repository = (
    StudyResultRepository(
        db_path
    )
)

result_service = (
    StudyResultService(
        db_path=db_path
    )
)


STATUS_LABELS = {
    "完了":
        StudyResultStatus.COMPLETED,

    "途中まで":
        StudyResultStatus.PARTIAL,

    "やらなかった":
        StudyResultStatus.NOT_DONE,
}
RESULT_STATUS_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "やらなかった",
}
result_flash_key = f"study-result-flash-{participant_id}"
result_flash = st.session_state.pop(result_flash_key, None)
if result_flash:
    st.success(result_flash)


def navigate_to_plan() -> None:
    st.switch_page("pages/02_plan.py")


def resolve_current_plan():
    return PlanVersionStatusService(db_path).get_status(
        participant_id=participant_id,
        now=now,
    )


def get_existing_result(
    plan_item_id: int,
):
    return (
        result_repository
        .get_by_plan_item(
            participant_id=(
                participant_id
            ),
            plan_item_id=(
                plan_item_id
            ),
        )
    )


def show_material_form(
    *,
    item,
    target,
    existing,
) -> None:
    form_key = (
        f"material-result-{item.id}"
    )

    with st.form(
        form_key,
        border=False,
    ):
        can_mark_partial = (
            item.range_start is not None
            and item.range_end is not None
            and item.range_start
            < item.range_end
        )
        status_options = tuple(
            label
            for label, option_status
            in STATUS_LABELS.items()
            if (
                option_status
                != StudyResultStatus.PARTIAL
                or can_mark_partial
            )
        )
        default_index = None

        if existing is not None:
            existing_label = next(
                (
                    label
                    for label, option_status
                    in STATUS_LABELS.items()
                    if option_status
                    == existing.status
                ),
                None,
            )
            if existing_label in status_options:
                default_index = (
                    status_options.index(
                        existing_label
                    )
                )

        label = st.radio(
            "結果",
            options=status_options,
            index=default_index,
            horizontal=True,
            key=(
                f"material-status-"
                f"{item.id}"
            ),
        )

        if label is None:
            status = None
        else:
            status = STATUS_LABELS[label]

        actual_end_position = None

        if (
            status
            == StudyResultStatus.PARTIAL
        ):
            if not can_mark_partial:
                st.error(
                    "この教材範囲では"
                    "「途中まで」を記録できません。"
                )

            else:
                max_partial = (
                    item.range_end - 1
                )

                default_value = (
                    item.range_start
                )

                if (
                    existing is not None
                    and existing
                    .actual_end_position
                    is not None
                ):
                    default_value = (
                        existing
                        .actual_end_position
                    )

                actual_end_position = (
                    st.number_input(
                        "最後に完了した位置",
                        min_value=(
                            item.range_start
                        ),
                        max_value=(
                            max_partial
                        ),
                        value=(
                            min(
                                max(
                                    default_value,
                                    item.range_start,
                                ),
                                max_partial,
                            )
                        ),
                        step=1,
                        key=(
                            "material-partial-"
                            f"{item.id}"
                        ),
                    )
                )

        elif (
            status
            == StudyResultStatus.COMPLETED
        ):
            default_completed = (
                item.range_end
                if (
                    item.range_end
                    is not None
                )
                else 1
            )

            if (
                existing is not None
                and existing
                .actual_end_position
                is not None
            ):
                default_completed = (
                    existing
                    .actual_end_position
                )

            advanced = st.checkbox(
                "予定より先まで進んだ",
                value=(
                    existing is not None
                    and item.range_end
                    is not None
                    and existing
                    .actual_end_position
                    is not None
                    and existing
                    .actual_end_position
                    > item.range_end
                ),
                key=(
                    "material-advanced-"
                    f"{item.id}"
                ),
            )

            if advanced:
                actual_end_position = (
                    st.number_input(
                        "実際に完了した最後の位置",
                        min_value=(
                            item.range_end
                            if (
                                item.range_end
                                is not None
                            )
                            else 1
                        ),
                        value=(
                            default_completed
                        ),
                        step=1,
                        key=(
                            "material-completed-"
                            f"{item.id}"
                        ),
                    )
                )

        button_label = (
            "実績を修正"
            if existing is not None
            else "実績を保存"
        )

        submitted = (
            st.form_submit_button(
                button_label,
                type="primary",
                # disabled=status is None,
            )
        )

    if not submitted:
        return

    try:
        if existing is None:
            result_service.record(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    item.id
                ),
                status=status,
                actual_end_position=(
                    int(
                        actual_end_position
                    )
                    if (
                        actual_end_position
                        is not None
                    )
                    else None
                ),
                now=now_jst(),
            )

        else:
            result_service.correct(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    item.id
                ),
                status=status,
                actual_end_position=(
                    int(
                        actual_end_position
                    )
                    if (
                        actual_end_position
                        is not None
                    )
                    else None
                ),
                now=now_jst(),
            )

        st.session_state[result_flash_key] = (
            "学習結果を記録しました。"
            if existing is None
            else "学習結果を修正しました。"
        )
        st.rerun()

    except Exception as exc:
        logger.exception("Failed to save study result")
        st.error(
            user_message_for_exception(
                exc
            )
        )


def show_theme_form(
    *,
    item,
    target,
    existing,
) -> None:
    form_key = (
        f"theme-result-{item.id}"
    )

    with st.form(
        form_key,
        border=False,
    ):
        default_index = None

        if existing is not None:
            if (
                existing.status
                == StudyResultStatus
                .COMPLETED
            ):
                default_index = 0

            elif (
                existing.status
                == StudyResultStatus
                .PARTIAL
            ):
                default_index = 1

            else:
                default_index = 2

        label = st.radio(
            "結果",
            options=tuple(STATUS_LABELS.keys()),
            index=default_index,
            horizontal=True,
            key=(
                f"theme-status-{item.id}"
            ),
        )

        if label is None:
            status = None
        else:
            status = STATUS_LABELS[label]

        actual_minutes_default = (
            item.planned_minutes
        )

        if (
            existing is not None
            and existing.actual_minutes
            is not None
        ):
            actual_minutes_default = (
                existing.actual_minutes
            )

        actual_minutes = (
            st.number_input(
                "実際に取り組んだ時間（分）",
                min_value=0,
                value=int(
                    actual_minutes_default
                ),
                step=5,
                key=(
                    "theme-minutes-"
                    f"{item.id}"
                ),
            )
        )

        feeling_options = (
            "短く感じた",
            "ちょうどよかった",
            "長く感じた",
        )

        feeling_index = 0

        if (
            existing is not None
            and existing.time_feeling
            in feeling_options
        ):
            feeling_index = (
                feeling_options.index(
                    existing.time_feeling
                )
            )

        time_feeling = (
            st.selectbox(
                "時間の感覚",
                options=(
                    feeling_options
                ),
                index=feeling_index,
                key=(
                    "theme-feeling-"
                    f"{item.id}"
                ),
            )
        )

        memo = st.text_area(
            "メモ（任意）",
            value=(
                existing.memo
                if (
                    existing is not None
                    and existing.memo
                    is not None
                )
                else ""
            ),
            key=(
                "theme-memo-"
                f"{item.id}"
            ),
        )

        button_label = (
            "実績を修正"
            if existing is not None
            else "実績を保存"
        )

        submitted = (
            st.form_submit_button(
                button_label,
                type="primary",
                # disabled=status is None,
            )
        )

    if not submitted:
        return

    try:
        kwargs = {
            "participant_id":
                participant_id,

            "plan_item_id":
                item.id,

            "status":
                status,

            "actual_minutes":
                int(
                    actual_minutes
                ),

            "time_feeling":
                (
                    time_feeling
                    if time_feeling
                    else None
                ),

            "memo":
                (
                    memo.strip()
                    if memo.strip()
                    else None
                ),

            "now":
                now_jst(),
        }

        if existing is None:
            result_service.record(
                **kwargs
            )

        else:
            result_service.correct(
                **kwargs
            )

        st.session_state[result_flash_key] = (
            "学習結果を記録しました。"
            if existing is None
            else "学習結果を修正しました。"
        )
        st.rerun()

    except Exception as exc:
        logger.exception("Failed to save study result")
        st.error(
            user_message_for_exception(
                exc
            )
        )


st.title(
    "今日の学習・実績"
)
WEEKDAY_LABELS = ("月", "火", "水", "木", "金", "土", "日")
st.write(
    today.strftime("%Y年%m月%d日")
    + f"（{WEEKDAY_LABELS[today.weekday()]}）"
)

try:
    plan_status = resolve_current_plan()
except Exception:
    logger.exception("Failed to resolve current plan")
    st.error("学習計画を確認できませんでした。")
    st.stop()

plan = plan_status.active_plan
if plan is None and plan_status.next_plan is not None:
    st.info(
        "学習計画はありますが、まだ適用開始前です。"
        f" 開始予定：{format_datetime(plan_status.next_plan.effective_from)}"
    )
    st.page_link("pages/02_plan.py", label="学習計画を確認する")
    st.stop()

if plan is None:
    st.info(
        "まだ学習計画がありません。計画を作成すると、ここで今日の予定を確認できます。"
    )
    if st.button(
        "学習計画を作成する",
        key="today-no-plan",
        type="primary",
    ):
        navigate_to_plan()
    st.stop()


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
    logger.exception("Failed to load today's plan items")
    st.error(
        "今日の予定を読み込めませんでした。"
    )

    st.stop()


targets_by_id = {
    target.id: target
    for target in study_targets
}


today_items = [
    item
    for item in plan_items
    if (
        to_jst(
            item.start_at
        ).date()
        == today
    )
]


today_items.sort(
    key=lambda item: (
        item.start_at,
        item.id,
    )
)

active_today_items = [
    item for item in today_items if not item.is_cancelled
]
cancelled_today_items = [
    item for item in today_items if item.is_cancelled
]
today_results = {
    item.id: get_existing_result(item.id)
    for item in active_today_items
}
recorded_count = sum(
    result is not None for result in today_results.values()
)
today_planned_minutes = sum(
    item.planned_minutes for item in active_today_items
)

overview_first_row = st.columns(2)
with overview_first_row[0].container(border=True):
    st.metric("今日の予定", f"{len(active_today_items)}件")
with overview_first_row[1].container(border=True):
    st.metric("予定時間", f"{today_planned_minutes}分")

overview_second_row = st.columns(2)
with overview_second_row[0].container(border=True):
    st.metric("記録済み", f"{recorded_count}件")
with overview_second_row[1].container(border=True):
    st.metric(
        "未記録",
        f"{len(active_today_items) - recorded_count}件",
    )
if active_today_items:
    st.progress(
        recorded_count / len(active_today_items),
        text="記録の入力状況（学習の達成率ではありません）",
    )

if not active_today_items:
    st.info("今日の学習予定はありません。")
    st.page_link("pages/02_plan.py", label="7日間の学習計画を見る")

if cancelled_today_items:
    st.caption(
        f"キャンセル済みの予定：{len(cancelled_today_items)}件"
        "（予定数・予定時間には含めていません）"
    )


for item in today_items:
    target = targets_by_id.get(
        item.study_target_id
    )

    if target is None:
        continue

    with st.container(
        border=True
    ):
        st.markdown(
            f"### "
            f"{format_time(item.start_at)}"
            "〜"
            f"{format_time(item.end_at)}"
        )

        st.write(
            format_plan_item_work(
                item=item,
                target=target,
            )
        )

        st.caption(
            f"予定時間: "
            f"{item.planned_minutes}分"
        )

        if item.is_cancelled:
            st.warning(
                "この予定はキャンセルされています。"
            )

            continue

        existing = today_results[item.id]

        if existing is None:
            st.caption("記録：未記録")

        else:
            st.caption(
                f"記録：{RESULT_STATUS_LABELS[existing.status]}"
            )

        open_key = f"study-result-open-{item.id}"
        is_open = st.session_state.get(open_key, existing is None)
        if existing is not None and st.button(
            "記録を修正する",
            key=f"{open_key}-toggle",
            use_container_width=True,
        ):
            is_open = not is_open
            st.session_state[open_key] = is_open
            st.rerun()
        if is_open:
            if target.kind == StudyTargetKind.MATERIAL:
                show_material_form(
                    item=item,
                    target=target,
                    existing=existing,
                )
            elif target.kind == StudyTargetKind.THEME:
                show_theme_form(
                    item=item,
                    target=target,
                    existing=existing,
                )