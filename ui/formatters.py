from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from domain.enums import (
    Importance,
    PlanItemOrigin,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    Goal,
    PlanItem,
    StudyTarget,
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


def scheduled_remainder_sources(items: Sequence[PlanItem]) -> set[int]:
    return {
        item.carried_from_plan_item_id for item in items
        if item.origin == PlanItemOrigin.USER_CREATED and not item.is_cancelled
        and item.carried_from_plan_item_id is not None
    }


def group_adjacent_plan_items(
    items: Sequence[PlanItem],
) -> list[tuple[PlanItem, ...]]:
    """Same-day items for one target become one display card only if adjacent."""
    ordered_items = sorted(
        items,
        key=_plan_item_sort_key,
    )

    groups: list[list[PlanItem]] = []

    for item in ordered_items:
        if groups:
            previous = groups[-1][-1]
            can_group = (
                not item.is_cancelled
                and not previous.is_cancelled
                and not (
                    item.origin == PlanItemOrigin.USER_CREATED and item.carried_from_plan_item_id is not None
                    or previous.origin == PlanItemOrigin.USER_CREATED and previous.carried_from_plan_item_id is not None
                )
                and item.study_target_id
                == previous.study_target_id
                and _plan_item_study_date(item)
                == _plan_item_study_date(previous)
                and (
                    item.sequence_in_day is None
                    or previous.sequence_in_day is None
                    or item.sequence_in_day
                    == previous.sequence_in_day + 1
                )
            )
            if can_group:
                groups[-1].append(item)
                continue

        groups.append([item])

    return [
        tuple(group)
        for group in groups
    ]


def _plan_item_study_date(item: PlanItem):
    if item.study_date is not None:
        return item.study_date
    assert item.start_at is not None
    return to_jst(item.start_at).date()


def _plan_item_sort_key(item: PlanItem):
    if item.study_date is not None:
        return (item.study_date, 1, item.sequence_in_day, item.id)
    assert item.start_at is not None
    return (to_jst(item.start_at).date(), 0, item.start_at, item.id)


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
            and item.range_start
            <= ranges[-1][1] + 1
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
