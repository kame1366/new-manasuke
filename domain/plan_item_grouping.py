"""Group adjacent individual study schedules for display and batch recording."""

from collections.abc import Sequence
from datetime import date

from domain.enums import PlanItemOrigin
from domain.models import PlanItem
from domain.time_rules import to_jst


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
                and item.study_cycle is None
                and previous.study_cycle is None
                and not (
                    item.origin == PlanItemOrigin.USER_CREATED and item.carried_from_plan_item_id is not None
                    or previous.origin == PlanItemOrigin.USER_CREATED and previous.carried_from_plan_item_id is not None
                )
                and item.plan_id == previous.plan_id
                and item.study_target_id
                == previous.study_target_id
                and plan_item_study_date(item)
                == plan_item_study_date(previous)
                and (
                    (
                        item.start_at is not None
                        and previous.end_at == item.start_at
                    )
                    or (
                        item.start_at is None
                        and previous.start_at is None
                        and item.sequence_in_day is not None
                        and previous.sequence_in_day is not None
                        and item.sequence_in_day == previous.sequence_in_day + 1
                    )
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


def plan_item_study_date(item: PlanItem) -> date:
    if item.study_date is not None:
        return item.study_date
    assert item.start_at is not None
    return to_jst(item.start_at).date()


def _plan_item_sort_key(item: PlanItem):
    if item.study_date is not None:
        return (item.study_date, 1, item.sequence_in_day, item.id)
    assert item.start_at is not None
    return (to_jst(item.start_at).date(), 0, item.start_at, item.id)


