"""Translate AI day/quantity decisions into concrete, validated plan work."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from ai.day_planning_models import DayAllocation, DayPlanningOutput
from ai.errors import (
    AIOutputInvalidError,
    AIPlacementInvalidError,
    AIStudyBreakError,
    AIStudyWorkloadError,
)
from domain.enums import StudyTargetKind
from domain.models import Goal, StudyTarget
from domain.theme_work import theme_remaining_minutes
from domain.time_rules import floor_to_5_minutes, to_jst
from planning.daily_plan_allocator import DailyPlanTask, _goal_deadline_date
from planning.free_slot_builder import FreeSlot
from planning.placement_engine import PlacementEngine
from planning.study_breaks import (
    MAX_CONTINUOUS_STUDY_MINUTES,
    MIN_BREAK_MINUTES,
    fixed_study_intervals,
    placement_interval,
    recovery_witness_slots,
    valid_study_timeline,
)
from planning.study_workload import WorkloadRequirement
from planning.study_sessions import uses_sessions
from planning.target_coverage import validate_covered_target_ids
from planning.work_chunk_builder import WorkChunk, scheduled_duration_minutes
from planning.work_segment_builder import WorkSegment


@dataclass(frozen=True)
class Candidate:
    id: int
    target_id: int
    amount: int
    minutes_per_unit: float
    required: bool
    deadline: date | None
    range_start: int | None = None
    chunk: WorkChunk | None = None
    actual_deadline: date | None = None
    overdue: bool = False
    recurring: bool = False
    session_days: tuple[date, ...] = ()
    session_required: bool = False
    session_minimum: int = 0
    study_cycle: int | None = None
    eligible_days: tuple[date, ...] = ()

    def payload(self) -> dict:
        result = {
            "id": self.id,
            "target_id": self.target_id,
            "amount": self.amount,
            "minutes_per_unit": self.minutes_per_unit,
            "required": self.required,
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "actual_deadline": self.actual_deadline.isoformat()
            if self.actual_deadline
            else None,
            "range_start": self.range_start,
        }
        if self.overdue:
            result["overdue"] = True
        if self.recurring:
            result["recurring"] = True
        if self.session_days:
            result.update(
                session_days=[day.isoformat() for day in self.session_days],
                session_required=self.session_required,
                session_minimum=self.session_minimum,
            )
        if self.study_cycle is not None:
            result.update(study_cycle=self.study_cycle, eligible_days=[day.isoformat() for day in self.eligible_days])
        if self.chunk:
            result.update(
                {
                    "scheduled_minutes": self.chunk.scheduled_duration_minutes,
                    "not_before": self.chunk.not_before.isoformat()
                    if self.chunk.not_before
                    else None,
                    "finish_before": self.chunk.must_finish_before.isoformat()
                    if self.chunk.must_finish_before
                    else None,
                }
            )
        return result


def daily_candidates(
    segments: Sequence[WorkSegment],
    targets: Sequence[StudyTarget],
    goals: Sequence[Goal],
    start: date,
    end: date,
    *,
    effective_from: datetime | None = None,
    recurring_budget: int = 30,
    theme_completed_minutes_by_target: Mapping[int, int] | None = None,
) -> list[Candidate]:
    goal_by_id = {goal.id: goal for goal in goals}
    completed = theme_completed_minutes_by_target or {}
    candidates = []
    for target in targets:
        if uses_sessions(target):
            continue
        continuing_theme = target.kind == StudyTargetKind.THEME and (
            theme_remaining_minutes(target, goals, completed.get(target.id, 0)) is None
        )
        target_segments = [
            segment for segment in segments if segment.study_target_id == target.id
        ]
        if target.kind == StudyTargetKind.MATERIAL:
            # WorkSegment intentionally omits non-goal tails in other callers.
            # Construct the remaining registered path, including discontinuous ranges.
            path = [
                position
                for r in sorted(target.ranges, key=lambda r: r.sequence_no)
                for position in range(r.start_position, r.end_position + 1)
            ]
            if target.next_position not in path:
                continue  # WorkSegmentBuilder already validated the completed-position case.
            path = [position for position in path[path.index(target.next_position) :]
                    if not target.has_confirmed_position(position)]
            groups = []
            for position in path:
                relevant = [
                    goal_by_id[g]
                    for segment in target_segments
                    if segment.range_start <= position <= segment.range_end
                    for g in segment.required_by_goal_ids
                ]
                deadlines = [_goal_deadline_date(goal) for goal in relevant]
                if target.deadline_date is not None:
                    deadlines.append(target.deadline_date)
                deadline = min(deadlines, default=None)
                overdue = (
                    deadline is not None and deadline < start
                    or effective_from is not None and any(goal.deadline_at <= effective_from for goal in relevant)
                )
                if (
                    groups
                    and groups[-1][1] + 1 == position
                    and groups[-1][2:] == (deadline, overdue)
                ):
                    groups[-1] = (groups[-1][0], position, deadline, overdue)
                else:
                    groups.append((position, position, deadline, overdue))
            work = [
                (
                    first,
                    last - first + 1,
                    float(target.estimated_minutes_per_unit),
                    deadline,
                    overdue,
                )
                for first, last, deadline, overdue in groups
            ]
        else:
            work = []
            for segment in target_segments:
                deadlines = [
                    _goal_deadline_date(goal_by_id[g])
                    for g in segment.required_by_goal_ids
                ]
                if target.deadline_date is not None:
                    deadlines.append(target.deadline_date)
                deadline = min(deadlines, default=None)
                overdue = (
                    deadline is not None and deadline < start
                    or effective_from is not None and any(
                        goal_by_id[g].deadline_at <= effective_from for g in segment.required_by_goal_ids
                    )
                )
                work.append((None, segment.theme_minutes, 1.0, deadline, overdue))
        recurring = continuing_theme and target.deadline_date is None
        if recurring:
            # An open-ended preparation/practice theme is recurring study, not
            # a finite 30-minute remainder for the whole week.
            work = [(None, max(30, recurring_budget), 1.0, None, False)]
        elif continuing_theme and not work:
            overdue = target.deadline_date is not None and target.deadline_date < start
            work = [(None, 30, 1.0, target.deadline_date, overdue)]
        for first, amount, minutes_per_unit, deadline, overdue in work:
            latest = max(start, min(deadline, end)) if deadline else None
            candidates.append(
                Candidate(
                    len(candidates) + 1,
                    target.id,
                    amount,
                    minutes_per_unit,
                    deadline is not None and deadline <= end,
                    latest,
                    first,
                    actual_deadline=deadline,
                    overdue=overdue,
                    recurring=recurring,
                )
            )
    return candidates


def detailed_candidates(
    chunks: Sequence[WorkChunk], targets: Sequence[StudyTarget], goals: Sequence[Goal],
    *, theme_completed_minutes_by_target: Mapping[int, int] | None = None,
) -> list[Candidate]:
    targets_by_id = {t.id: t for t in targets}
    completed = theme_completed_minutes_by_target or {}
    goals_by_id = {g.id: g for g in goals}
    candidates = []
    positions = {
        t.id: {
            position: index
            for index, position in enumerate(
                p
                for r in sorted(t.ranges, key=lambda r: r.sequence_no)
                for p in range(r.start_position, r.end_position + 1)
            )
        }
        for t in targets
        if t.kind == StudyTargetKind.MATERIAL
    }

    def candidate_order(c):
        order = (
            positions[c.study_target_id][c.range_start]
            if c.kind == StudyTargetKind.MATERIAL
            else c.sequence_no
        )
        return c.study_target_id, order

    for chunk in sorted(chunks, key=candidate_order):
        material = chunk.kind == StudyTargetKind.MATERIAL
        amount = (
            chunk.range_end - chunk.range_start + 1
            if material
            else chunk.theme_minute_end - chunk.theme_minute_start
        )
        deadline = (
            (to_jst(chunk.must_finish_before) - timedelta(microseconds=1)).date()
            if chunk.must_finish_before
            else None
        )
        real_deadlines = [
            _goal_deadline_date(goals_by_id[g]) for g in chunk.required_by_goal_ids
        ]
        target_deadline = targets_by_id[chunk.study_target_id].deadline_date
        if target_deadline is not None:
            real_deadlines.append(target_deadline)
        actual_deadline = min(real_deadlines, default=None)
        candidates.append(
            Candidate(
                len(candidates) + 1,
                chunk.study_target_id,
                amount,
                chunk.estimated_minutes / amount,
                chunk.mandatory,
                deadline,
                chunk.range_start,
                chunk,
                actual_deadline,
                recurring=(
                    not material and target_deadline is None
                    and theme_remaining_minutes(targets_by_id[chunk.study_target_id], goals, completed.get(chunk.study_target_id, 0)) is None
                    and not chunk.mandatory
                ),
            )
        )
    return candidates


def _first_optional_by_target(
    candidates: Sequence[Candidate], already_scheduled: Iterable[int] = (),
) -> dict[int, Candidate]:
    covered = {c.target_id for c in candidates if c.required} | set(already_scheduled)
    first = {}
    for candidate in candidates:
        if candidate.target_id not in covered:
            first.setdefault(candidate.target_id, candidate)
    return first


def _daily_coverage_work(candidates: Sequence[Candidate], days: Sequence[date]) -> list[Candidate]:
    # One real unit of work is enough to establish weekly coverage. Keep the
    # remaining work optional, so a tiny time target cannot exclude a task.
    return [
        replace(c, amount=1, required=True, deadline=c.deadline or days[-1])
        for c in _first_optional_by_target(candidates).values()
    ]


def _fit_quantity(candidate: Candidate, amount: int, minutes: int, *, detailed: bool) -> int:
    """Return an allocatable prefix without inventing fractional material units."""
    if minutes <= 0:
        return 0
    quantity = min(amount, math.floor(minutes / candidate.minutes_per_unit + 1e-9))
    while quantity:
        estimate = quantity * candidate.minutes_per_unit
        duration = scheduled_duration_minutes(estimate) if detailed else math.ceil(estimate)
        if duration <= minutes:
            return quantity
        quantity -= 1
    return 0


def _paced_amount_for_day(remaining: int, day: date, daily_capacity, *, theme: bool) -> int:
    """Spread a paced prefix in proportion to the remaining week's time."""
    capacity = sum(minutes for study_day, minutes in daily_capacity.items() if study_day >= day)
    if not capacity:
        return remaining
    proportional = (remaining * daily_capacity[day] + capacity - 1) // capacity
    return min(remaining, max(10 if theme else 1, proportional))


def _reference_row(candidate: Candidate, day: date, amount: int, pause: int) -> DayAllocation:
    return DayAllocation(
        day=day, candidate_id=candidate.id, study_target_id=candidate.target_id,
        amount=amount, reason="deadline" if candidate.actual_deadline else "balance",
        review_minutes=0, review_from=None, break_before_minutes=pause,
    )


def daily_workload_witness(
    candidates, study_targets: dict[date, int], *, earliest_by_target=None,
    paced_target_ids=(), reference_rows: list[DayAllocation] | None = None,
    reserve_coverage: bool = False,
) -> WorkloadRequirement:
    """Only enforce workload that can be assigned within the day references."""
    days = tuple(study_targets)
    loads = dict.fromkeys(days, 0)
    used_by_target = defaultdict(int)
    last_day = dict(earliest_by_target or {})
    paced = set(paced_target_ids)
    coverage = _daily_coverage_work(candidates, days) if reserve_coverage else []
    required = sorted([*(c for c in candidates if c.required), *coverage], key=lambda c: (c.deadline, c.id))
    reserved_ids = {c.id for c in coverage}
    overloaded = False
    recurring = any(c.recurring for c in candidates)
    # Schedule deadline work first. If the normal budget is insufficient, the
    # existing deadline-overload validator remains authoritative.
    for c in required:
        remaining = c.amount
        earliest = last_day.get(c.target_id, days[0])
        for day in days:
            if day > c.deadline or not remaining:
                break
            if day < last_day.get(c.target_id, days[0]):
                continue
            while remaining:
                available = study_targets[day] - loads[day]
                limit = max(MAX_CONTINUOUS_STUDY_MINUTES, math.ceil(c.minutes_per_unit))
                quantity = _fit_quantity(c, remaining, min(available, limit), detailed=False)
                if not quantity:
                    break
                minutes = math.ceil(quantity * c.minutes_per_unit)
                if reference_rows is not None:
                    reference_rows.append(_reference_row(c, day, quantity, MIN_BREAK_MINUTES if loads[day] else 0))
                loads[day] += minutes
                used_by_target[c.target_id] += minutes
                last_day[c.target_id] = day
                remaining -= quantity
        if remaining and not reserve_coverage:
            return WorkloadRequirement(study_targets, {}, 0)
        if remaining:
            # The reference may exceed the soft daily target for required work
            # or the minimum contact with a target. The actual overload proof
            # in allocate_daily still decides whether this solution is valid.
            available_days = [day for day in days if earliest <= day <= c.deadline]
            if not available_days:
                return WorkloadRequirement(study_targets, {}, 0)
            extra = defaultdict(int)
            unit_minutes = math.ceil(c.minutes_per_unit)
            for _ in range(remaining):
                day = min(available_days, key=lambda d: (
                    max(0, loads[d] + unit_minutes - study_targets[d]) - max(0, loads[d] - study_targets[d]),
                    max(0, loads[d] - study_targets[d]), d,
                ))
                extra[day] += 1
                loads[day] += unit_minutes
                used_by_target[c.target_id] += unit_minutes
                last_day[c.target_id] = max(last_day.get(c.target_id, day), day)
            if reference_rows is not None:
                block = max(1, math.floor(MAX_CONTINUOUS_STUDY_MINUTES / c.minutes_per_unit))
                for day, amount in extra.items():
                    while amount:
                        quantity = min(block, amount)
                        reference_rows.append(_reference_row(c, day, quantity, MIN_BREAK_MINUTES))
                        amount -= quantity
            overloaded = True

    queues = defaultdict(deque)
    for c in candidates:
        remaining = c.amount - int(c.id in reserved_ids)
        if not c.required and remaining:
            queues[c.target_id].append((c, remaining))
    for day in days:
        daily_capacity = {d: max(0, study_targets[d] - loads[d]) for d in days}
        pace_remaining = {
            target_id: _paced_amount_for_day(
                sum(amount for _, amount in queue), day, daily_capacity,
                theme=queue[0][0].range_start is None,
            ) for target_id, queue in queues.items() if target_id in paced and queue
        }
        while loads[day] < study_targets[day]:
            available = study_targets[day] - loads[day]
            progress = False
            for target_id in sorted(queues, key=lambda t: (used_by_target[t] > 0, t not in paced, used_by_target[t], t)):
                if not queues[target_id] or day < last_day.get(target_id, days[0]):
                    continue
                c, remaining = queues[target_id][0]
                if c.deadline is not None and day > c.deadline:
                    continue
                limit = max(MAX_CONTINUOUS_STUDY_MINUTES, math.ceil(c.minutes_per_unit))
                pace_limit = pace_remaining.get(target_id, remaining)
                if c.actual_deadline is not None and c.actual_deadline <= days[-1]:
                    pace_limit = remaining
                quantity = _fit_quantity(c, min(remaining, pace_limit), min(available, limit), detailed=False)
                if not quantity:
                    continue
                minutes = math.ceil(quantity * c.minutes_per_unit)
                if reference_rows is not None:
                    reference_rows.append(_reference_row(c, day, quantity, MIN_BREAK_MINUTES if loads[day] else 0))
                loads[day] += minutes
                used_by_target[target_id] += minutes
                if target_id in pace_remaining:
                    pace_remaining[target_id] = max(0, pace_remaining[target_id] - quantity)
                queues[target_id].popleft()
                if quantity < remaining:
                    queues[target_id].appendleft((c, remaining - quantity))
                progress = True
                break
            if not progress:
                break
    # A study-volume floor must be compatible with weekly target coverage.
    # This greedy witness may miss a target even when a different allocation
    # fits, so leave the reference as guidance if coverage wasn't established.
    if any(
        not used_by_target[c.target_id] and c.target_id not in (earliest_by_target or {})
        for c in candidates
    ):
        return WorkloadRequirement(study_targets, {}, 0)
    if reference_rows is not None:
        reference_rows.sort(key=lambda row: row.day)
    if overloaded:
        return WorkloadRequirement(study_targets, {}, 0)
    return WorkloadRequirement.from_witness(study_targets, loads, recurring=recurring)


def _candidate_chunk(candidate: Candidate, offset: int, amount: int, *, label: str) -> WorkChunk:
    chunk = candidate.chunk
    assert chunk is not None
    if offset == 0 and amount == candidate.amount:
        return chunk
    estimate = amount * candidate.minutes_per_unit
    changes = {
        "chunk_id": f"{chunk.chunk_id}:{label}:{offset}",
        "estimated_minutes": estimate,
        "scheduled_duration_minutes": scheduled_duration_minutes(estimate),
    }
    if candidate.range_start is not None:
        changes.update(range_start=candidate.range_start + offset,
                       range_end=candidate.range_start + offset + amount - 1)
    else:
        changes.update(theme_minute_start=chunk.theme_minute_start + offset,
                       theme_minute_end=chunk.theme_minute_start + offset + amount)
    return replace(chunk, **changes)


def _reserve_detailed_sessions(sessions, slots, fixed, placed, study_targets):
    """Bounded search for required sessions and one minimum session per target.

    A failure is only a failure to find a reference. AI may still find a valid
    schedule. Prefer sessions within the daily reference, then use real free
    time for the minimum coverage that the final validator permits.
    """
    engine = PlacementEngine()
    gap = timedelta(minutes=MIN_BREAK_MINUTES)
    # Bound alternative orders/placements even on highly fragmented calendars.
    remaining_nodes = 0

    def choices(candidate, amount, open_slots, timeline, loads, cursor, allow_overload):
        chunk = _candidate_chunk(candidate, 0, amount, label="COVERAGE")
        duration = timedelta(minutes=chunk.scheduled_duration_minutes)
        result = []
        for slot in open_slots:
            earliest = max(slot.start_at, chunk.not_before or slot.start_at)
            if candidate.range_start is not None:
                earliest = max(earliest, cursor.get(candidate.target_id, earliest))
            latest = floor_to_5_minutes(min(slot.end_at, chunk.must_finish_before or slot.end_at) - duration)
            if latest < earliest:
                continue
            # Earliest, earliest after recovery, and right-aligned allow a
            # constrained session to use the other side of a window later.
            seen = set()
            for anchor in (earliest, earliest + gap, latest):
                if anchor > latest:
                    continue
                outcome = engine.place_chunk(chunk=chunk, free_slots=(slot,),
                                             additional_not_before=anchor, prefer_new_study_day=False)
                placement = outcome.placement
                if placement is None or placement.start_at in seen:
                    continue
                seen.add(placement.start_at)
                day = to_jst(placement.start_at).date()
                if day not in study_targets or (candidate.deadline and day > candidate.deadline):
                    continue
                interval = placement_interval(placement)
                if not valid_study_timeline([*timeline, interval]):
                    continue
                overload = max(0, loads[day] + chunk.scheduled_duration_minutes - study_targets[day])
                if overload and not allow_overload and not candidate.required:
                    continue
                result.append((overload, placement, slot, outcome.remaining_slots))
        return sorted(result, key=lambda option: (option[0], option[1].start_at))

    def search(pending, open_slots, rows, allow_overload):
        nonlocal remaining_nodes
        remaining_nodes -= 1
        if not pending:
            return rows, open_slots
        if remaining_nodes <= 0:
            return None
        timeline = [*fixed, *(placement_interval(p) for p, _, _ in rows)]
        loads = dict.fromkeys(study_targets, 0)
        cursor = {}
        for placement, candidate, _ in rows:
            day = to_jst(placement.start_at).date()
            loads[day] += placement.chunk.scheduled_duration_minutes
            if candidate.range_start is not None:
                cursor[candidate.target_id] = max(cursor.get(candidate.target_id, placement.end_at), placement.end_at)
        # Only the next pending material candidate for each target is ready.
        ready = []
        seen_material = set()
        for candidate, amount in pending:
            if candidate.range_start is not None:
                if candidate.target_id in seen_material:
                    continue
                seen_material.add(candidate.target_id)
            options = choices(candidate, amount, open_slots, timeline, loads, cursor, allow_overload)
            if not options:
                return None
            ready.append((candidate, amount, options))
        candidate, amount, options = min(ready, key=lambda entry: (
            len({option[2] for option in entry[2]}),
            -entry[2][0][1].chunk.scheduled_duration_minutes,
            entry[0].id,
        ))
        rest = [entry for entry in pending if entry[0].id != candidate.id]
        for _, placement, slot, unused in options[:24]:
            remaining = [s for s in open_slots if s != slot] + list(unused)
            result = search(rest, remaining, [*rows, (placement, candidate, amount)], allow_overload)
            if result is not None:
                return result
            if remaining_nodes <= 0:
                break
        return None

    # Already-given mandatory placements must themselves respect recovery.
    if not valid_study_timeline([*fixed, *(placement_interval(p) for p, _, _ in placed)]):
        return None
    try:
        for allow_overload in (False, True):
            remaining_nodes = max(256, len(sessions) + 1)
            result = search(list(sessions), list(slots), list(placed), allow_overload)
            if result is not None:
                return result
    except RecursionError:
        pass
    return None


def detailed_workload_witness(
    candidates, study_targets: dict[date, int], remaining_slots,
    mandatory_placements=(), fixed_items=(), *, paced_target_ids=(),
    reference_rows: list[DayAllocation] | None = None,
    reserve_coverage: bool = False, all_slots: Sequence[FreeSlot] = (),
) -> WorkloadRequirement:
    """Construct a conservative rest-aware workload using actual free windows."""
    fixed = fixed_study_intervals(fixed_items)
    by_chunk_id = {c.chunk.chunk_id: c for c in candidates if c.chunk is not None}
    timed_rows = [(p, by_chunk_id[p.chunk.chunk_id], by_chunk_id[p.chunk.chunk_id].amount)
                  for p in mandatory_placements if p.chunk.chunk_id in by_chunk_id]
    if reserve_coverage:
        fixed_ids = {item.study_target_id for item in fixed_items if not item.is_cancelled}
        minimum_sessions = [
            (c, _fit_quantity(c, c.amount, scheduled_duration_minutes(c.minutes_per_unit), detailed=True))
            for c in _first_optional_by_target(candidates, fixed_ids).values()
        ]
        reserved = None
        if len(timed_rows) == len(mandatory_placements) == sum(c.required for c in candidates):
            reserved = _reserve_detailed_sessions(minimum_sessions, remaining_slots, fixed, timed_rows, study_targets)
        if reserved is None and all_slots:
            # A greedy mandatory schedule can occupy a window needed by an
            # uncovered target. Search both kinds of session together instead.
            sessions = sorted([*((c, c.amount) for c in candidates if c.required), *minimum_sessions],
                              key=lambda entry: entry[0].id)
            reserved = _reserve_detailed_sessions(sessions, all_slots, fixed, [], study_targets)
        if reserved is None:
            return WorkloadRequirement(study_targets, {}, 0)
        timed_rows, remaining_slots = reserved
        mandatory_placements = [p for p, _, _ in timed_rows]
    timeline = fixed + [placement_interval(p) for p in mandatory_placements]
    if not valid_study_timeline(timeline):
        return WorkloadRequirement(study_targets, {}, 0)
    loads = dict.fromkeys(study_targets, 0)
    used_by_target = defaultdict(int)
    cursor = {}
    paced = set(paced_target_ids)
    for placement in mandatory_placements:
        day = to_jst(placement.start_at).date()
        target_id = placement.chunk.study_target_id
        minutes = placement.chunk.scheduled_duration_minutes
        loads[day] += minutes
        used_by_target[target_id] += minutes
        cursor[target_id] = max(cursor.get(target_id, placement.end_at), placement.end_at)
    for item in fixed_items:
        if not item.is_cancelled:
            used_by_target[item.study_target_id] += item.planned_minutes
    reserved_amounts = {c.id: amount for _, c, amount in timed_rows if not c.required}
    # This partition is a proof, not an instruction to use fixed-length breaks
    # in the generated plan. AI still selects the actual schedule and pauses.
    recovery_slack = {}
    if any(c.recurring for c in candidates):
        # In a tight calendar, allow the AI to choose a longer break than the
        # shortest gap used by the feasibility proof. Full references remain
        # enforceable whenever sufficient calendar time is available.
        for day, goal in study_targets.items():
            raw_minutes = loads[day] + sum(
                slot.duration_minutes for slot in remaining_slots
                if to_jst(slot.start_at).date() == day
            )
            breaks = max(0, (goal - 1) // MAX_CONTINUOUS_STUDY_MINUTES)
            if raw_minutes - goal < breaks * 10:
                recovery_slack[day] = min(15, breaks * MIN_BREAK_MINUTES)
    slots = list(recovery_witness_slots(remaining_slots, timeline))
    queues = defaultdict(deque)
    for c in candidates:
        offset = reserved_amounts.get(c.id, 0)
        if not c.required and offset < c.amount:
            queues[c.target_id].append((c, offset))
    engine = PlacementEngine()
    for day, goal in study_targets.items():
        daily_capacity = {d: max(0, study_targets[d] - loads[d]) for d in study_targets}
        pace_remaining = {
            target_id: _paced_amount_for_day(
                sum(c.amount - offset for c, offset in queue), day, daily_capacity,
                theme=queue[0][0].range_start is None,
            ) for target_id, queue in queues.items() if target_id in paced and queue
        }
        while loads[day] < goal:
            progress = False
            for target_id in sorted(queues, key=lambda t: (used_by_target[t] > 0, t not in paced, used_by_target[t], t)):
                if not queues[target_id]:
                    continue
                c, offset = queues[target_id][0]
                chunk = c.chunk
                assert chunk is not None
                for slot in sorted(slots, key=lambda value: value.start_at):
                    if to_jst(slot.start_at).date() != day:
                        continue
                    start = max(slot.start_at, chunk.not_before or slot.start_at)
                    if c.range_start is not None:
                        start = max(start, cursor.get(target_id, start))
                    end = min(slot.end_at, chunk.must_finish_before or slot.end_at)
                    capacity = min(goal - loads[day], int((end - start).total_seconds() // 60))
                    pace_limit = pace_remaining.get(target_id, c.amount - offset)
                    if c.actual_deadline is not None and c.actual_deadline <= max(study_targets):
                        pace_limit = c.amount - offset
                    quantity = _fit_quantity(c, min(c.amount - offset, pace_limit), capacity, detailed=True)
                    if not quantity:
                        continue
                    optional_chunk = _candidate_chunk(c, offset, quantity, label="WITNESS")
                    outcome = engine.place_chunk(
                        chunk=optional_chunk, free_slots=(slot,),
                        additional_not_before=start, prefer_new_study_day=False,
                    )
                    if outcome.placement is None:
                        continue
                    interval = placement_interval(outcome.placement)
                    if not valid_study_timeline([*timeline, interval]):
                        continue
                    timeline.append(interval)
                    if reference_rows is not None:
                        timed_rows.append((outcome.placement, c, quantity))
                    slots.remove(slot)
                    slots.extend(outcome.remaining_slots)
                    loads[day] += optional_chunk.scheduled_duration_minutes
                    used_by_target[target_id] += optional_chunk.scheduled_duration_minutes
                    cursor[target_id] = outcome.placement.end_at
                    if target_id in pace_remaining:
                        pace_remaining[target_id] = max(0, pace_remaining[target_id] - quantity)
                    queues[target_id].popleft()
                    if offset + quantity < c.amount:
                        queues[target_id].appendleft((c, offset + quantity))
                    progress = True
                    break
                if progress:
                    break
            if not progress:
                break
    if any(not used_by_target[c.target_id] for c in candidates):
        return WorkloadRequirement(study_targets, {}, 0)
    if reference_rows is not None:
        previous_end = None
        for placement, candidate, amount in sorted(timed_rows, key=lambda row: row[0].start_at):
            day = to_jst(placement.start_at).date()
            previous_ends = [i.end_at for i in fixed if i.end_at <= placement.start_at
                             and to_jst(i.end_at).date() == day]
            if previous_end is not None and to_jst(previous_end).date() == day:
                previous_ends.append(previous_end)
            pause = int((placement.start_at - max(previous_ends)).total_seconds() // 60) if previous_ends else 0
            reference_rows.append(_reference_row(candidate, day, amount, pause))
            previous_end = placement.end_at
    return WorkloadRequirement.from_witness(
        study_targets, loads, recurring=any(c.recurring for c in candidates),
        recovery_slack=recovery_slack,
    )


def validate_detailed_workload(
    placements, workload: WorkloadRequirement, *, candidates=(), already_scheduled=(),
) -> None:
    loads = defaultdict(int)
    for placement in placements:
        loads[to_jst(placement.start_at).date()] += placement.chunk.scheduled_duration_minutes
    workload.validate(loads)
    coverage = _first_optional_by_target(candidates, already_scheduled)
    coverage_minutes = defaultdict(int)
    for placement in placements:
        candidate = coverage.pop(placement.chunk.study_target_id, None)
        if candidate is not None:
            minimum = scheduled_duration_minutes(candidate.minutes_per_unit)
            if placement.chunk.scheduled_duration_minutes == minimum and not placement.review_minutes:
                coverage_minutes[to_jst(placement.start_at).date()] += minimum
    # A registered indivisible material unit may cross the reference, but
    # avoid filling further discretionary time once the reference is met.
    for day, goal in workload.targets.items():
        if loads[day] <= goal:
            continue
        entries = [p for p in placements if to_jst(p.start_at).date() == day]
        optional = [p for p in entries if not p.chunk.mandatory]
        if not optional and not any(p.review_minutes for p in entries):
            continue
        # A time reference may flex for the first real unit of each target.
        # Calendar windows and recovery are still checked by placement.
        if (
            not any(p.review_minutes for p in entries)
            and sum(p.chunk.scheduled_duration_minutes for p in optional) == coverage_minutes[day]
        ):
            continue
        if any(
            p.chunk.range_start is not None and p.chunk.range_start == p.chunk.range_end
            and goal > 0
            and loads[day] - p.chunk.scheduled_duration_minutes < goal
            and p.review_minutes == 0
            for p in optional
        ):
            continue
        raise AIStudyWorkloadError(
            f"{day.isoformat()} exceeds its {goal}-minute discretionary study target. "
            "Keep deadline work and reduce optional study, leaving time for recovery."
        )


def validate_target_coverage(
    output: DayPlanningOutput, required_target_ids: Iterable[int],
    already_scheduled: Iterable[int] = (),
) -> None:
    included = {row.study_target_id for row in output.allocations} | set(already_scheduled)
    validate_covered_target_ids(required_target_ids, included)


def build_payload(
    *,
    candidates,
    targets,
    policies,
    goals,
    days,
    mode,
    daily_target,
    slots=(),
    completed=None,
    required_target_ids,
    already_scheduled_target_ids=(),
    fixed_items=(),
    workload: WorkloadRequirement | None = None,
    weekly_progress=(),
):
    by_target = defaultdict(list)
    for candidate in candidates:
        by_target[candidate.target_id].append(candidate)
    # Interleave candidate lists while retaining each material's registered
    # order. Large theme budgets should not bury all other targets at the end.
    ordered = [
        group[index]
        for index in range(max((len(group) for group in by_target.values()), default=0))
        for group in by_target.values() if index < len(group)
    ]
    return {
        "mode": mode.value,
        "maximum_continuous_study_minutes": MAX_CONTINUOUS_STUDY_MINUTES,
        "fixed_study_sessions": [
            [item.start_at.isoformat(), item.end_at.isoformat()] for item in fixed_items
        ],
        "required_target_ids": sorted(set(required_target_ids) - set(already_scheduled_target_ids)),
        "weekly_progress": list(weekly_progress),
        "already_scheduled_target_ids": sorted(already_scheduled_target_ids),
        "days": [day.isoformat() for day in days],
        "daily_target_minutes": daily_target,
        "study_target_minutes_by_day": {day.isoformat(): minutes for day, minutes in workload.targets.items()} if workload else {},
        "minimum_study_minutes_by_day": {day.isoformat(): minutes for day, minutes in workload.minimum_by_day.items()} if workload else {},
        "minimum_total_study_minutes": workload.minimum_total if workload else 0,
        "targets": [
            {
                "id": t.id,
                "kind": t.kind.value,
                "unit": t.unit_type.value if t.unit_type else None,
                "title": t.title[:120],
                "deadline_date": t.deadline_date.isoformat() if t.deadline_date else None,
                "cadence": t.cadence.to_storage() if t.cadence else None,
                "next_position": t.next_position,
                "registered_ranges": [
                    [r.start_position, r.end_position] for r in t.ranges
                ],
                "theme_completed_minutes": (completed or {}).get(t.id, 0),
                "confirmed_ranges": list(t.independently_completed),
            }
            for t in targets
        ],
        "policies": [
            {
                "id": p.study_target_id,
                "purpose": p.purpose[:120] or None,
                "priority": p.policy_priority.value,
                "normal_minutes": p.normal_minutes,
                "normal_sessions": p.normal_sessions_per_week,
                "minimum_minutes": p.minimum_minutes,
                "minimum_sessions": p.minimum_sessions_per_week,
            }
            for p in policies
        ],
        "goals": [
            {
                "target_id": g.study_target_id,
                "deadline": g.deadline_at.isoformat(),
                "date_only": g.deadline_is_date_only,
                "importance": g.importance.value,
            }
            for g in goals
        ],
        "candidates": [c.payload() for c in ordered],
        "free_slots": [[s.start_at.isoformat(), s.end_at.isoformat()] for s in slots],
    }


def _reason(row: DayAllocation, candidate: Candidate) -> str:
    if row.reason in {"deadline", "early"}:
        if candidate.actual_deadline is None or (
            row.reason == "early" and row.day >= candidate.actual_deadline
        ):
            raise AIOutputInvalidError("deadline reason does not match candidate/date")
    if candidate.actual_deadline is not None and (candidate.overdue or row.day > candidate.actual_deadline):
        return f"{candidate.actual_deadline:%m/%d}の締切に間に合わない残り作業を進めるため。"
    if row.reason in {"deadline", "early"}:
        deadline = candidate.actual_deadline.strftime("%m/%d")
        return (
            f"{deadline}までの作業を早めに進め、締切までに余裕を作るため。"
            if row.reason == "early"
            else f"{deadline}までに必要な作業を進めるため。"
        )
    if row.reason == "policy":
        return "学習方針に沿って取り組む機会を確保するため。"
    return "残っている作業量を踏まえ、日ごとの負荷を調整するため。"


def validate_rows(
    output: DayPlanningOutput, candidates: Sequence[Candidate], days: Sequence[date]
):
    by_id = {c.id: c for c in candidates}
    used: dict[int, int] = defaultdict(int)
    previous_day = days[0]
    session_days = set()
    cycles_by_day = {}
    by_target: dict[int, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        by_target[candidate.target_id].append(candidate)
    for row in output.allocations:
        candidate = by_id.get(row.candidate_id)
        if candidate is None or candidate.target_id != row.study_target_id:
            raise AIOutputInvalidError("unknown candidate or target")
        if row.day not in days or row.day < previous_day:
            raise AIOutputInvalidError("date outside horizon or out of order")
        if candidate.deadline and row.day > candidate.deadline:
            raise AIOutputInvalidError("candidate after its deadline")
        if candidate.session_days:
            key = (candidate.target_id, row.day)
            if row.day not in candidate.session_days or key in session_days or used[candidate.id]:
                raise AIOutputInvalidError(f"Session {candidate.id}: choose one unused date from session_days.")
            if row.amount < candidate.session_minimum:
                raise AIOutputInvalidError(f"Session {candidate.id}: amount is below session_minimum.")
            session_days.add(key)
        if candidate.study_cycle is not None:
            key = (candidate.target_id, row.day)
            cycle = cycles_by_day.setdefault(key, candidate.study_cycle)
            if row.day not in candidate.eligible_days or cycle != candidate.study_cycle:
                raise AIOutputInvalidError("Use an eligible date and at most one cycle per target on each date.")
        previous_day = row.day
        if used[candidate.id] + row.amount > candidate.amount:
            raise AIOutputInvalidError(
                f"Candidate {candidate.id} for target {candidate.target_id} exceeds its weekly amount: "
                f"{used[candidate.id] + row.amount}/{candidate.amount}. Reduce the quantity."
            )
        # A later material range may never skip earlier new work.
        if candidate.range_start is not None:
            for predecessor in by_target[candidate.target_id]:
                if predecessor.id == candidate.id:
                    break
                if used[predecessor.id] != predecessor.amount:
                    raise AIOutputInvalidError("material sequence has a gap")
        offset = used[candidate.id]
        used[candidate.id] += row.amount
        reason = _reason(row, candidate)
        if candidate.actual_deadline is not None and candidate.actual_deadline > days[-1]:
            reason = f"{candidate.actual_deadline:%m/%d}の期限から逆算した今週分の学習を進めるため。"
        yield row, candidate, offset, reason
    if any(c.required and used[c.id] != c.amount for c in candidates):
        raise AIOutputInvalidError("required work is missing")
    if missing := [c.id for c in candidates if c.session_required and not used[c.id]]:
        raise AIOutputInvalidError(f"Required sessions are missing: {missing}.")


def _review(row, candidate, targets, previous, completed):
    if not row.review_minutes:
        if row.review_from is not None:
            raise AIOutputInvalidError("review reference without time")
        return None
    target = targets[candidate.target_id]
    if row.review_from is None:
        raise AIOutputInvalidError("review requires a reference")
    if row.review_from == 0:
        # Confirmed progress only. Never infer textbook contents.
        if target.kind == StudyTargetKind.MATERIAL:
            positions = [
                p
                for r in sorted(target.ranges, key=lambda r: r.sequence_no)
                for p in range(r.start_position, r.end_position + 1)
            ]
            try:
                index = positions.index(target.next_position)
            except ValueError:
                index = (
                    len(positions)
                    if positions and target.next_position == positions[-1] + 1
                    else 0
                )
            if not index:
                raise AIOutputInvalidError("no confirmed material range for review")
            content = f"{positions[index - 1]}（学習済み位置）"
        else:
            if not completed.get(target.id, 0):
                raise AIOutputInvalidError("no confirmed theme progress for review")
            content = "記録済みの学習内容"
    else:
        prior = previous.get(row.review_from)
        if prior is None or prior[0] != target.id or prior[1] >= row.day:
            raise AIOutputInvalidError("review needs earlier work on the same target")
        content = f"{prior[1].strftime('%m/%d')}の{prior[2]}"
    # The condition remains valid even if a prior plan item or progress is edited.
    return f"{content}を学習済みなら、{row.review_minutes}分、見ずに思い出す復習。未学習なら新規作業を優先。"


def _review_reason(reason, row):
    if row.review_minutes == 0:
        return reason
    if row.review_from == 0:
        return reason + " 学習済みの内容を思い出す練習も行うため。"
    return reason + " 先行予定の学習内容に別の日に再接触し、思い出す練習も行うため。"


def daily_deadline_loads(candidates, days, daily_target):
    """Cumulative required minutes and the soft target through each planning day."""
    return [
        (
            day,
            math.ceil(sum(c.amount * c.minutes_per_unit for c in candidates
                          if c.required and c.deadline <= day)),
            sum(daily_target[d] for d in days if d <= day)
            if isinstance(daily_target, dict) else (index + 1) * daily_target,
        )
        for index, day in enumerate(days)
    ]


def daily_indivisible_excess(candidates, daily_target):
    return sum(
        c.amount * max(
            0,
            math.ceil(c.minutes_per_unit) - (
                max(minutes for day, minutes in daily_target.items() if day <= c.deadline)
                if isinstance(daily_target, Mapping) else daily_target
            ),
        )
        for c in candidates
        if c.required and c.range_start is not None
    )


def allocate_daily(output, candidates, days, targets, daily_target, completed, *, workload=None):
    target_map = {t.id: t for t in targets}
    previous = {}
    tasks = []
    loads = defaultdict(int)
    sequences = defaultdict(int)
    optional = defaultdict(int)
    required_loads = defaultdict(int)
    last_required_day = {}
    coverage = _daily_coverage_work(candidates, days)
    coverage_candidate_ids = {c.id for c in coverage}
    coverage_loads = defaultdict(int)
    previous_day = None
    continuous_minutes = 0
    for row, candidate, offset, reason in validate_rows(output, candidates, days):
        description = _review(row, candidate, target_map, previous, completed)
        minutes = (
            math.ceil(row.amount * candidate.minutes_per_unit) + row.review_minutes
        )
        if row.day != previous_day or row.break_before_minutes >= MIN_BREAK_MINUTES:
            continuous_minutes = 0
        long_unit = (
            candidate.range_start is not None and row.amount == 1
            and candidate.minutes_per_unit > MAX_CONTINUOUS_STUDY_MINUTES
            and row.review_minutes == 0
        )
        if continuous_minutes + minutes > MAX_CONTINUOUS_STUDY_MINUTES and not (
            continuous_minutes == 0 and long_unit
        ):
            raise AIStudyBreakError(
                f"Continuous study is too long on {row.day}, candidate {candidate.id}. Split divisible work into shorter rows and choose "
                "positive break_before_minutes between study blocks."
            )
        continuous_minutes += minutes
        previous_day = row.day
        first = (
            candidate.range_start + offset
            if candidate.range_start is not None
            else None
        )
        last = first + row.amount - 1 if first is not None else None
        previous[candidate.id] = (
            candidate.target_id,
            row.day,
            f"{first}〜{last}" if first is not None else "先行予定で扱った内容",
        )
        tasks.append(
            DailyPlanTask(
                row.day,
                sequences[row.day],
                candidate.target_id,
                minutes,
                first,
                last,
                description,
                _review_reason(reason, row),
                row.review_minutes,
                candidate.study_cycle,
            )
        )
        loads[row.day] += minutes
        sequences[row.day] += 1
        coverage_minutes = 0
        if offset == 0 and candidate.id in coverage_candidate_ids:
            coverage_minutes = math.ceil(candidate.minutes_per_unit)
            coverage_loads[row.day] += coverage_minutes
        optional[row.day] += (minutes - coverage_minutes) if not candidate.required else row.review_minutes
        if candidate.required:
            required_loads[row.day] += minutes - row.review_minutes
            last_required_day[candidate.target_id] = row.day
    if candidates and not tasks and (
        workload is None or workload.minimum_total or any(c.required for c in candidates)
    ):
        raise AIOutputInvalidError("no work allocated")
    if workload is not None:
        workload.validate(loads)
    # The explicit target remains a soft ceiling for deadline work. Default
    # study references apply to optional work too, without treating an
    # unconfigured calendar as the learner's personal time limit.
    if workload is not None:
        caps = workload.targets
    elif daily_target is not None:
        caps = daily_target if isinstance(daily_target, Mapping) else {day: daily_target for day in days}
    else:
        caps = None
    if caps is not None:
        overloaded = [day for day in days if loads[day] > caps[day]]
        if any(optional[day] for day in overloaded):
            raise AIStudyWorkloadError(
                "Optional work beyond minimum target coverage or review exceeds daily study target: "
                + ", ".join(f"{day}: {loads[day]}/{caps[day]} minutes" for day in overloaded if optional[day])
            )
        obligations = [*(c for c in candidates if c.required), *coverage]
        required_excess = max(
            [0] + [
                sum(math.ceil(c.amount * c.minutes_per_unit) for c in obligations if c.deadline <= day)
                - sum(caps[d] for d in days if d <= day)
                for day in days
            ]
        )
        indivisible_excess = daily_indivisible_excess(obligations, caps)
        excess = sum(loads[day] - caps[day] for day in overloaded)
        if (daily_target is not None or any(coverage_loads[day] for day in overloaded)) and excess > max(required_excess, indivisible_excess) and not _proven_minimal_overload(
            obligations, days, caps, excess
        ):
            raise AIStudyWorkloadError("Daily target overload is not necessary for deadlines or minimum weekly target coverage.")
        if workload is not None and workload.minimum_total == 0 and required_loads:
            # The normal budget could not contain the mandatory work. Check
            # what can still fit once the AI has assigned that deadline work.
            residual = {day: max(0, caps[day] - required_loads[day]) for day in days}
            remaining = daily_workload_witness(
                [c for c in candidates if not c.required], residual,
                earliest_by_target=last_required_day,
            )
            remaining.validate({day: optional[day] + coverage_loads[day] for day in days})
        tasks = [
            replace(
                task,
                reason=f"{task.reason} この日は締切に必要な作業や全タスクの学習機会を確保するため、日次目安{caps[task.study_date]}分に対して{loads[task.study_date]}分を予定した。",
            ) if task.study_date in overloaded else task
            for task in tasks
        ]
    return tuple(tasks)


def _proven_minimal_overload(candidates, days, caps, excess):
    """Search for a smaller overload, including indivisible units and rounding.

    The search relaxes ordering (so a proof of impossibility is still sound).
    On a large search, reject excess unless its necessity can be established.
    """
    from functools import lru_cache

    required = sorted(
        (c for c in candidates if c.required),
        key=lambda c: (c.deadline, -c.minutes_per_unit),
    )
    budget = excess - 1
    visited = 0

    class SearchLimit(Exception):
        pass

    @lru_cache(maxsize=30000)
    def possible(index, loads):
        nonlocal visited
        visited += 1
        if visited > 30000:
            raise SearchLimit
        if index == len(required):
            return True
        c = required[index]
        last = days.index(c.deadline)

        def distribute(day_index, remaining, current):
            nonlocal visited
            visited += 1
            if visited > 30000:
                raise SearchLimit
            if remaining == 0:
                return possible(index + 1, current)
            if day_index > last:
                return False
            target = caps[days[day_index]]
            over = sum(max(0, load - caps[day]) for day, load in zip(days, current))
            available = max(0, target - current[day_index]) + budget - over
            if current[day_index] > target:
                available = budget - over
            count = min(
                remaining, max(0, math.floor(available / c.minutes_per_unit + 1e-9))
            )
            for quantity in range(count, -1, -1):
                load = current[day_index] + math.ceil(quantity * c.minutes_per_unit)
                updated = current[:day_index] + (load,) + current[day_index + 1 :]
                if sum(
                    max(0, value - caps[day]) for day, value in zip(days, updated)
                ) <= budget and distribute(
                    day_index + 1, remaining - quantity, updated
                ):
                    return True
            return False

        return distribute(0, c.amount, loads)

    try:
        return not possible(0, (0,) * len(days))
    except (SearchLimit, RecursionError):
        return False


def place_detailed(output, candidates, days, targets, slots, completed, *, fixed_items=()):
    target_map = {t.id: t for t in targets}
    previous = {}
    placements = []
    remaining = tuple(slots)
    cursor = None
    fixed = fixed_study_intervals(fixed_items)
    engine = PlacementEngine()
    for row, candidate, offset, reason in validate_rows(output, candidates, days):
        chunk = _candidate_chunk(candidate, offset, row.amount, label="DAY")
        description = _review(row, candidate, target_map, previous, completed)
        chunk = replace(
            chunk,
            scheduled_duration_minutes=chunk.scheduled_duration_minutes
            + row.review_minutes,
        )
        outcome = used_slot = None
        for slot in sorted(remaining, key=lambda slot: slot.start_at):
            if to_jst(slot.start_at).date() != row.day:
                continue
            earliest = cursor
            # A fixed session can be the most recent study, even when there
            # is no generated row on that day yet. Existing gaps already count.
            previous_ends = [
                interval.end_at for interval in fixed
                if interval.end_at <= slot.start_at and to_jst(interval.end_at).date() == row.day
            ]
            if cursor is not None and to_jst(cursor).date() == row.day:
                previous_ends.append(cursor)
            if previous_ends and row.break_before_minutes:
                earliest = max(previous_ends) + timedelta(minutes=row.break_before_minutes)
            proposed = engine.place_chunk(
                chunk=chunk, free_slots=(slot,), additional_not_before=earliest,
                prefer_new_study_day=False,
            )
            if proposed.placement is not None:
                outcome, used_slot = proposed, slot
                break
        if outcome is None:
            if row.break_before_minutes:
                raise AIStudyBreakError(
                    f"Candidate {candidate.id} on {row.day}: the selected study duration plus break cannot fit the available slot. "
                    "Choose another day/order or reduce optional workload while retaining recovery."
                )
            raise AIPlacementInvalidError(
                f"Candidate {candidate.id} on {row.day}: selected day/order cannot fit the available slots"
            )
        placed = replace(
            outcome.placement,
            reason=_review_reason(reason, row),
            work_description=description,
            review_minutes=row.review_minutes,
        )
        placements.append(placed)
        cursor = placed.end_at
        # Only consume the chosen slot. A row's requested break must not
        # shorten other free windows around later fixed study sessions.
        remaining = tuple(s for s in remaining if s != used_slot) + outcome.remaining_slots
        previous[candidate.id] = (
            candidate.target_id,
            row.day,
            f"{chunk.range_start}〜{chunk.range_end}"
            if chunk.range_start is not None
            else "先行予定で扱った内容",
        )
    if not valid_study_timeline([*fixed, *(placement_interval(p) for p in placements)]):
        raise AIStudyBreakError(
            "The actual schedule contains prolonged uninterrupted study. Choose breaks between "
            "study blocks, including around fixed sessions, and split divisible work."
        )
    return tuple(placements)
