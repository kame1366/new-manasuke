"""Public-facing Japanese labels and date-only deadline rendering."""

from dataclasses import replace
from datetime import datetime

import pytest

from domain.enums import (
    GoalType,
    Importance,
    PlanItemOrigin,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.models import Goal, PlanItem, StudyResult, StudyTarget
from domain.time_rules import JST
from services.remaining_study_service import remaining_work
from ui.formatters import (
    format_goal_deadline,
    format_importance,
    format_plan_item_work,
    format_plan_items_work,
    group_adjacent_plan_items,
)


def _target(unit_type: UnitType) -> StudyTarget:
    return StudyTarget(
        id=1, participant_id="test", kind=StudyTargetKind.MATERIAL,
        title="数学 基礎問題集", unit_type=unit_type,
        next_position=1, estimated_minutes_per_unit=4,
    )


def _item() -> PlanItem:
    return PlanItem(
        id=1, plan_id=1, study_target_id=1,
        start_at=datetime(2026, 10, 16, 18, 0, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 18, 30, tzinfo=JST),
        origin=PlanItemOrigin.SYSTEM_GENERATED, planned_minutes=30,
        range_start=6, range_end=12,
    )


def test_plan_item_unit_types_are_japanese():
    item = _item()
    assert format_plan_item_work(item=item, target=_target(UnitType.PROBLEM)) == (
        "数学 基礎問題集 問題6〜12"
    )
    assert format_plan_item_work(item=item, target=_target(UnitType.WORD)) == (
        "数学 基礎問題集 単語6〜12"
    )


def test_single_material_position_is_not_rendered_as_a_range():
    item = replace(
        _item(),
        range_start=4,
        range_end=4,
    )

    assert format_plan_item_work(
        item=item,
        target=_target(UnitType.PROBLEM),
    ) == "数学 基礎問題集 問題4"


def test_adjacent_material_plan_items_render_as_one_combined_range():
    first = replace(
        _item(),
        range_start=3,
        range_end=4,
    )
    second = replace(
        _item(),
        id=2,
        start_at=datetime(2026, 10, 16, 18, 30, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 19, 0, tzinfo=JST),
        range_start=5,
        range_end=7,
    )

    assert format_plan_items_work(
        items=(first, second),
        target=_target(UnitType.PROBLEM),
    ) == "数学 基礎問題集 問題3〜7"


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (None, "英作文練習"),
        ("目的に沿った演習に取り組み、要点を3つ記録する", "英作文練習"),
        ("目的に沿った演習に取り組み、要点を3つ記録するの続き", "英作文練習の続き"),
        ("時制を使い分ける練習", "英作文練習｜時制を使い分ける練習"),
        ("英作文練習の続き", "英作文練習の続き"),
    ],
)
def test_theme_cards_use_the_registered_name_and_preserve_meaningful_descriptions(description, expected):
    target = StudyTarget(id=1, participant_id="test", kind=StudyTargetKind.THEME, title="英作文練習")
    item = replace(_item(), range_start=None, range_end=None, work_description=description)
    assert format_plan_item_work(item=item, target=target) == expected
    assert format_plan_items_work(items=(item, replace(item, id=2)), target=target) == expected


@pytest.mark.parametrize("status", [StudyResultStatus.PARTIAL, StudyResultStatus.NOT_DONE])
def test_rescheduling_a_legacy_theme_uses_its_name_for_remaining_work(status):
    target = StudyTarget(id=1, participant_id="test", kind=StudyTargetKind.THEME, title="日本史の復習")
    item = replace(
        _item(), range_start=None, range_end=None,
        work_description="目的に沿った演習に取り組み、要点を3つ記録する",
    )
    result = StudyResult(id=1, participant_id="test", plan_item_id=item.id, study_target_id=target.id, status=status)
    remainder = remaining_work(item, target, result)
    assert remainder is not None
    expected = "日本史の復習の続き" if status == StudyResultStatus.PARTIAL else "日本史の復習"
    assert format_plan_item_work(item=remainder, target=target) == expected
    assert remainder.carried_from_plan_item_id == item.id


def test_plan_item_cards_group_only_adjacent_same_day_targets():
    first = replace(
        _item(),
        start_at=datetime(2026, 10, 16, 8, 0, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 8, 15, tzinfo=JST),
    )
    second = replace(
        first,
        id=2,
        start_at=datetime(2026, 10, 16, 8, 15, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 8, 30, tzinfo=JST),
    )
    intervening_target = replace(
        first,
        id=3,
        study_target_id=2,
        start_at=datetime(2026, 10, 16, 8, 30, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 8, 45, tzinfo=JST),
    )
    later_same_target = replace(
        first,
        id=4,
        start_at=datetime(2026, 10, 16, 8, 45, tzinfo=JST),
        end_at=datetime(2026, 10, 16, 9, 0, tzinfo=JST),
    )
    next_day_same_target = replace(
        first,
        id=5,
        start_at=datetime(2026, 10, 17, 8, 0, tzinfo=JST),
        end_at=datetime(2026, 10, 17, 8, 15, tzinfo=JST),
    )

    groups = group_adjacent_plan_items(
        [
            later_same_target,
            next_day_same_target,
            intervening_target,
            second,
            first,
        ]
    )

    assert [
        [item.id for item in group]
        for group in groups
    ] == [[1, 2], [3], [4], [5]]


def _goal(deadline: datetime, date_only: bool) -> Goal:
    return Goal(
        id=1, participant_id="test", study_target_id=1,
        goal_type=GoalType.TEST, title="テスト", deadline_at=deadline,
        importance=Importance.HIGH, deadline_is_date_only=date_only,
    )


def test_goal_deadline_date_only_shows_original_date():
    deadline = datetime(2026, 10, 26, 0, 0, tzinfo=JST)
    assert format_goal_deadline(_goal(deadline, True)) == "10/25まで"
    assert format_goal_deadline(_goal(deadline, False)) == "10/26 00:00"


def test_importance_labels():
    assert format_importance(Importance.HIGH) == "高"
    assert format_importance(Importance.MEDIUM) == "中"
    assert format_importance(Importance.LOW) == "低"


def test_settings_archive_is_not_in_normal_lists():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py").read_text(encoding="utf-8")
    assert "for target in active_study_targets:" in source
    assert "options=[target.id for target in active_study_targets]" in source


def test_plan_displays_entire_horizon():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "pages" / "02_plan.py").read_text(encoding="utf-8")
    assert "end_date = to_jst(plan.horizon_end - timedelta(microseconds=1)).date()" in source
    assert "if not day_items:" in source
    assert "PlanItemOrigin.USER_CREATED" in source


def test_grouping_preserves_clock_gaps_daily_order_and_remainders():
    first = _item()
    later = replace(first, id=2, start_at=first.end_at.replace(minute=40),
                    end_at=first.end_at.replace(hour=19, minute=10))
    joined = replace(later, id=3, start_at=later.end_at, end_at=later.end_at.replace(minute=40))
    assert [[i.id for i in group] for group in group_adjacent_plan_items([joined, first, later])] == [[1], [2, 3]]
    daily = replace(first, start_at=None, end_at=None, study_date=first.start_at.date(), sequence_in_day=0)
    second = replace(daily, id=2, sequence_in_day=1)
    remainder = replace(daily, id=3, sequence_in_day=2, origin=PlanItemOrigin.USER_CREATED, carried_from_plan_item_id=1)
    other = replace(daily, id=4, sequence_in_day=3, study_target_id=2)
    gap = replace(daily, id=5, sequence_in_day=5)
    assert [[i.id for i in group] for group in group_adjacent_plan_items([daily, second, remainder, other, gap])] == [[1, 2], [3], [4], [5]]
    assert format_plan_items_work(items=[replace(first, range_start=10, range_end=12),
                                        replace(later, range_start=1, range_end=2)],
                                  target=_target(UnitType.PROBLEM)).endswith("10〜12、1〜2")
