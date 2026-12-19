from datetime import date, datetime

from domain.enums import (
    GoalType,
    Importance,
    PlanningTimeMode,
    StudyTargetKind,
    UnitType,
)
from domain.models import Goal, LearningPolicy, StudyTarget
from domain.time_rules import JST
from planning.daily_plan_allocator import allocate_daily_work
from planning.work_segment_builder import WorkSegment


def _inputs(deadline_days: int):
    targets = [
        StudyTarget(
            id=target_id,
            participant_id="p1",
            kind=StudyTargetKind.MATERIAL,
            title=f"教材{target_id}",
            unit_type=UnitType.PAGE,
            next_position=1,
            estimated_minutes_per_unit=3,
        )
        for target_id in (1, 2)
    ]
    deadline = datetime(2026, 12, 16 + deadline_days, 0, 0, tzinfo=JST)
    goals = [
        Goal(
            id=target_id,
            participant_id="p1",
            study_target_id=target_id,
            goal_type=GoalType.ASSIGNMENT,
            title=f"締切{target_id}",
            deadline_at=deadline,
            deadline_is_date_only=True,
            importance=Importance.HIGH,
        )
        for target_id in (1, 2)
    ]
    policies = [
        LearningPolicy(
            study_target_id=target_id,
            purpose="範囲を理解する",
            policy_priority=Importance.HIGH,
        )
        for target_id in (1, 2)
    ]
    segments = [
        WorkSegment(
            study_target_id=target_id,
            kind=StudyTargetKind.MATERIAL,
            estimated_minutes=45,
            required_by_goal_ids=(target_id,),
            direct_goal_ids=(target_id,),
            range_start=1,
            range_end=15,
        )
        for target_id in (1, 2)
    ]
    return targets, goals, policies, segments


def _allocate(deadline_days: int, daily_target: int, weekend_target: int | None = None):
    targets, goals, policies, segments = _inputs(deadline_days)
    return allocate_daily_work(
        study_targets=targets,
        goals=goals,
        learning_policies=policies,
        work_segments=segments,
        effective_from=datetime(2026, 12, 16, 8, 0, tzinfo=JST),
        horizon_end=datetime(2026, 12, 23, 0, 0, tzinfo=JST),
        mode=PlanningTimeMode.DAILY_TARGET,
        daily_target_minutes=daily_target,
        weekend_target_minutes=weekend_target,
    )


def test_daily_target_spreads_work_under_target_when_deadline_allows():
    allocation = _allocate(deadline_days=2, daily_target=60)

    totals = {}
    for task in allocation.tasks:
        totals[task.study_date] = totals.get(task.study_date, 0) + task.planned_minutes

    assert sorted(totals.values()) == [30, 60]
    assert allocation.overloaded_dates == ()
    assert sum(totals.values()) == 90


def test_daily_target_uses_weekend_capacity():
    allocation = _allocate(deadline_days=5, daily_target=15, weekend_target=60)
    totals = {}
    for task in allocation.tasks:
        totals[task.study_date] = totals.get(task.study_date, 0) + task.planned_minutes
    assert totals == {
        date(2026, 12, 16): 15,
        date(2026, 12, 17): 15,
        date(2026, 12, 18): 15,
        date(2026, 12, 19): 45,
    }
    assert allocation.overloaded_dates == ()


def test_daily_target_exceeds_target_only_when_deadline_forces_it():
    allocation = _allocate(deadline_days=1, daily_target=60)

    totals = {}
    for task in allocation.tasks:
        totals[task.study_date] = totals.get(task.study_date, 0) + task.planned_minutes

    assert list(totals.values()) == [90]
    assert allocation.overloaded_dates == (date(2026, 12, 16),)


def test_unspecified_mode_ignores_saved_daily_target():
    targets, goals, policies, segments = _inputs(deadline_days=7)
    allocation = allocate_daily_work(
        study_targets=targets,
        goals=goals,
        learning_policies=policies,
        work_segments=segments,
        effective_from=datetime(2026, 12, 16, 8, 0, tzinfo=JST),
        horizon_end=datetime(2026, 12, 23, 0, 0, tzinfo=JST),
        mode=PlanningTimeMode.UNSPECIFIED,
        daily_target_minutes=5,
    )

    assert allocation.overloaded_dates == ()
    assert len({task.study_date for task in allocation.tasks}) > 1
    assert sum(task.planned_minutes for task in allocation.tasks) == 90
