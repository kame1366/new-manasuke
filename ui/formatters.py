from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from domain.enums import (
    Importance,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    Goal,
    PlanItem,
    StudyTarget,
)
from domain.plan_item_grouping import (
    group_adjacent_plan_items as group_adjacent_plan_items,
)
from domain.plan_item_grouping import (
    scheduled_remainder_sources as scheduled_remainder_sources,
)
from domain.plan_state import (
    PlanState,
)
from domain.time_rules import to_jst

PLAN_STATE_LABELS = {
    PlanState.CURRENT:
        "最新の計画",

    PlanState.OUTDATED_VALID:
        "設定変更前の計画",

    PlanState.OUTDATED_INVALID:
        "現在の条件では実行できない計画",

    PlanState.FUTURE_APPLICABLE:
        "これから有効になる計画",

    PlanState.SHADOWED:
        "過去の計画",

    PlanState.EXPIRED:
        "期限切れの計画",
}


def format_datetime(
    value: datetime | None,
) -> str:
    if value is None:
        return ""
    local = to_jst(
        value
    )

    return local.strftime(
        "%m/%d %H:%M"
    )


def format_time(
    value: datetime | None,
) -> str:
    if value is None:
        return ""
    local = to_jst(
        value
    )

    return local.strftime(
        "%H:%M"
    )



UNIT_TYPE_LABELS = {
    UnitType.PAGE: "ページ",
    UnitType.PROBLEM: "問題",
    UnitType.WORD: "単語",
    UnitType.SECTION: "セクション",
    UnitType.OTHER: "項目",
}

IMPORTANCE_LABELS = {
    Importance.HIGH: "高",
    Importance.MEDIUM: "中",
    Importance.LOW: "低",
}


def format_unit_type(unit_type: UnitType | None) -> str:
    if unit_type is None:
        return ""
    return UNIT_TYPE_LABELS.get(unit_type, unit_type.value)


def format_importance(importance: Importance) -> str:
    return IMPORTANCE_LABELS.get(importance, importance.value)


def format_goal_deadline(goal: Goal) -> str:
    """日付のみの期限はユーザーが選んだ日付として表示する。"""
    local = to_jst(goal.deadline_at)
    if goal.deadline_is_date_only:
        return (local.date() - timedelta(days=1)).strftime("%m/%dまで")
    return local.strftime("%m/%d %H:%M")


def format_plan_item_work(
    *,
    item: PlanItem,
    target: StudyTarget,
) -> str:
    if (
        target.kind
        == StudyTargetKind.MATERIAL
    ):
        if (
            item.range_start is None
            or item.range_end is None
        ):
            return target.title

        unit_label = format_unit_type(target.unit_type)
        position_label = (
            str(item.range_start)
            if item.range_start == item.range_end
            else (
                f"{item.range_start}〜"
                f"{item.range_end}"
            )
        )

        return (
            f"{target.title} "
            f"{unit_label}{position_label}"
            + (f"｜{item.work_description}" if item.work_description and "復習。" in item.work_description else "")
        )

    description = (item.work_description_for(target) or "").strip()
    if not description:
        return target.title
    if description.startswith(target.title):
        return description
    return f"{target.title}｜{description}"


def format_plan_item_label(item: PlanItem, target: StudyTarget | None) -> str:
    if target is None:
        return f"予定 {item.id}"
    if item.study_date is not None:
        date_label = f"{item.study_date:%m/%d}（{item.sequence_in_day + 1}番目）"
    else:
        date_label = f"{format_datetime(item.start_at)}〜{format_time(item.end_at)}"
    return f"{date_label}｜{format_plan_item_work(item=item, target=target)}"


def format_plan_items_work(
    *,
    items: Sequence[PlanItem],
    target: StudyTarget,
) -> str:
    if not items:
        raise ValueError(
            "items must not be empty"
        )

    if len(items) == 1:
        return format_plan_item_work(
            item=items[0],
            target=target,
        )

    if target.kind != StudyTargetKind.MATERIAL:
        descriptions = list(dict.fromkeys(
            format_plan_item_work(item=item, target=target)
            for item in items
        ))
        return "、".join(descriptions)

    ranges: list[list[int]] = []

    for item in items:
        if (
            item.range_start is None
            or item.range_end is None
        ):
            return target.title

        if (
            ranges
            and ranges[-1][0] <= item.range_start <= ranges[-1][1] + 1
        ):
            ranges[-1][1] = max(
                ranges[-1][1],
                item.range_end,
            )
        else:
            ranges.append(
                [
                    item.range_start,
                    item.range_end,
                ]
            )

    unit_label = format_unit_type(
        target.unit_type
    )
    position_labels = [
        (
            str(start)
            if start == end
            else f"{start}〜{end}"
        )
        for start, end in ranges
    ]

    return (
        f"{target.title} "
        f"{unit_label}{'、'.join(position_labels)}"
        + "".join(f"｜{description}" for description in dict.fromkeys(
            item.work_description for item in items if item.work_description and "復習。" in item.work_description))
    )
