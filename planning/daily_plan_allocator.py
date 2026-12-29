from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from domain.enums import Importance, PlanningTimeMode, StudyTargetKind
from domain.errors import DomainValidationError
from domain.models import Goal, LearningPolicy, StudyTarget
from domain.time_rules import daily_target_for_date, ensure_aware, to_jst
from planning.work_segment_builder import WorkSegment


@dataclass(frozen=True, slots=True)
class DailyPlanTask:
    study_date: date
    sequence_in_day: int
    study_target_id: int
    planned_minutes: int
    range_start: int | None = None
    range_end: int | None = None
    work_description: str | None = None
    reason: str | None = None
    review_minutes: int = 0
    study_cycle: int | None = None
    reflection_method: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class DailyPlanAllocation:
    tasks: tuple[DailyPlanTask, ...]
    overloaded_dates: tuple[date, ...]
    overdue_minutes: int


@dataclass(frozen=True, slots=True)
class _WorkAtom:
    target_id: int
    kind: StudyTargetKind
    estimated_minutes: float
    deadline: date
    priority_rank: int
    segment_order: int
    unit_order: int
    position: int | None = None


def allocate_daily_work(
    *,
    study_targets: Sequence[StudyTarget],
    goals: Sequence[Goal],
    learning_policies: Sequence[LearningPolicy],
    work_segments: Sequence[WorkSegment],
    effective_from: datetime,
    horizon_end: datetime,
    mode: PlanningTimeMode,
    daily_target_minutes: int | None,
    weekend_target_minutes: int | None = None,
) -> DailyPlanAllocation:
    ensure_aware(effective_from)
    ensure_aware(horizon_end)
    if mode == PlanningTimeMode.DETAILED:
        raise DomainValidationError("daily allocator cannot handle detailed mode")
    if mode == PlanningTimeMode.DAILY_TARGET and (
        daily_target_minutes is None
        or daily_target_minutes <= 0
        or daily_target_minutes % 5 != 0
        or (weekend_target_minutes is not None and (
            weekend_target_minutes <= 0 or weekend_target_minutes % 5 != 0
        ))
    ):
        raise DomainValidationError("daily target must be a positive multiple of 5")
    if effective_from >= horizon_end:
        raise DomainValidationError("planning horizon must be positive")

    start_date = to_jst(effective_from).date()
    end_date = (to_jst(horizon_end) - timedelta(microseconds=1)).date()
    days = tuple(
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    )
    targets_by_day: dict[date, int] = {}
    if mode == PlanningTimeMode.DAILY_TARGET:
        for day in days:
            target_minutes = daily_target_for_date(day, daily_target_minutes, weekend_target_minutes)
            assert target_minutes is not None
            targets_by_day[day] = target_minutes
    goals_by_id = {goal.id: goal for goal in goals}
    target_by_id = {target.id: target for target in study_targets}
    policy_by_target = {
        policy.study_target_id: policy for policy in learning_policies
    }

    atoms: list[_WorkAtom] = []
    overdue_minutes = 0
    for segment_order, segment in enumerate(work_segments):
        target = target_by_id.get(segment.study_target_id)
        if target is None:
            raise DomainValidationError(
                f"work segment references unknown target {segment.study_target_id}"
            )
        relevant_goals = [
            goals_by_id[goal_id]
            for goal_id in segment.required_by_goal_ids
            if goal_id in goals_by_id
        ]
        deadline = min(
            (_goal_deadline_date(goal) for goal in relevant_goals),
            default=end_date,
        )
        deadline = min(deadline, end_date)
        if deadline < start_date:
            overdue_minutes += math.ceil(segment.estimated_minutes)
            deadline = start_date
        priority = (
            policy_by_target[target.id].policy_priority
            if target.id in policy_by_target
            else Importance.MEDIUM
        )
        priority_rank = {
            Importance.HIGH: 0,
            Importance.MEDIUM: 1,
            Importance.LOW: 2,
        }[priority]

        if segment.kind == StudyTargetKind.MATERIAL:
            assert segment.range_start is not None
            assert segment.range_end is not None
            assert target.estimated_minutes_per_unit is not None
            for position in range(segment.range_start, segment.range_end + 1):
                atoms.append(
                    _WorkAtom(
                        target_id=target.id,
                        kind=segment.kind,
                        estimated_minutes=float(target.estimated_minutes_per_unit),
                        deadline=deadline,
                        priority_rank=priority_rank,
                        segment_order=segment_order,
                        unit_order=position,
                        position=position,
                    )
                )
        else:
            remaining = segment.estimated_minutes
            unit_order = 0
            while remaining > 0:
                minutes = min(5.0, remaining)
                atoms.append(
                    _WorkAtom(
                        target_id=target.id,
                        kind=segment.kind,
                        estimated_minutes=minutes,
                        deadline=deadline,
                        priority_rank=priority_rank,
                        segment_order=segment_order,
                        unit_order=unit_order,
                    )
                )
                remaining -= minutes
                unit_order += 1

    atoms.sort(
        key=lambda atom: (
            atom.deadline,
            atom.priority_rank,
            atom.target_id,
            atom.segment_order,
            atom.unit_order,
        )
    )

    load_by_day: dict[date, float] = defaultdict(float)
    atoms_by_day: dict[date, list[_WorkAtom]] = defaultdict(list)
    for atom in atoms:
        candidates = tuple(day for day in days if day <= atom.deadline)
        if not candidates:
            continue
        if mode == PlanningTimeMode.DAILY_TARGET:
            within_target = [
                day
                for day in candidates
                if load_by_day[day] + atom.estimated_minutes
                <= targets_by_day[day]
            ]
            chosen_day = (
                within_target[0]
                if within_target
                else min(candidates, key=lambda day: (load_by_day[day] - targets_by_day[day], day))
            )
        else:
            chosen_day = min(candidates, key=lambda day: (load_by_day[day], day))
        load_by_day[chosen_day] += atom.estimated_minutes
        atoms_by_day[chosen_day].append(atom)

    tasks: list[DailyPlanTask] = []
    overloaded_dates: list[date] = []
    for study_date in days:
        day_atoms = atoms_by_day[study_date]
        if (
            mode == PlanningTimeMode.DAILY_TARGET
            and load_by_day[study_date] > targets_by_day[study_date]
        ):
            overloaded_dates.append(study_date)

        grouped: list[list[_WorkAtom]] = []
        for atom in day_atoms:
            if grouped and _can_merge(grouped[-1][-1], atom):
                grouped[-1].append(atom)
            else:
                grouped.append([atom])

        for sequence, group in enumerate(grouped):
            first = group[0]
            estimated = sum(atom.estimated_minutes for atom in group)
            planned_minutes = max(1, math.ceil(estimated))
            positions = [atom.position for atom in group if atom.position is not None]
            tasks.append(
                DailyPlanTask(
                    study_date=study_date,
                    sequence_in_day=sequence,
                    study_target_id=first.target_id,
                    planned_minutes=planned_minutes,
                    range_start=min(positions) if positions else None,
                    range_end=max(positions) if positions else None,
                )
            )

    return DailyPlanAllocation(
        tasks=tuple(tasks),
        overloaded_dates=tuple(overloaded_dates),
        overdue_minutes=overdue_minutes,
    )


def _goal_deadline_date(goal: Goal) -> date:
    local = to_jst(goal.deadline_at)
    return local.date() - timedelta(days=1) if goal.deadline_is_date_only else local.date()


def _can_merge(previous: _WorkAtom, current: _WorkAtom) -> bool:
    if previous.target_id != current.target_id or previous.kind != current.kind:
        return False
    if current.kind == StudyTargetKind.MATERIAL:
        return previous.position is not None and current.position == previous.position + 1
    return True
