"""Translate AI day/quantity decisions into concrete, validated plan work."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from ai.day_planning_models import DayAllocation, DayPlanningOutput
from ai.errors import (
    AIOutputInvalidError,
    AIPlacementInvalidError,
    AIStudyBreakError,
    AIStudyWorkloadError,
    AITargetCoverageError,
)
from domain.enums import StudyTargetKind
from domain.models import Goal, StudyTarget
from domain.time_rules import to_jst
from planning.daily_plan_allocator import DailyPlanTask, _goal_deadline_date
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
) -> list[Candidate]:
    goal_by_id = {goal.id: goal for goal in goals}
    candidates = []
    for target in targets:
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
            path = path[path.index(target.next_position) :]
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
        recurring = (
            target.kind == StudyTargetKind.THEME and target.deadline_date is None
            and not any(goal.study_target_id == target.id and goal.target_minutes is not None for goal in goals)
        )
        if recurring:
            # An open-ended preparation/practice theme is recurring study, not
            # a finite 30-minute remainder for the whole week.
            work = [(None, max(30, recurring_budget), 1.0, None, False)]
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
    chunks: Sequence[WorkChunk], targets: Sequence[StudyTarget], goals: Sequence[Goal]
) -> list[Candidate]:
    targets_by_id = {t.id: t for t in targets}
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
                    and not any(g.study_target_id == chunk.study_target_id and g.target_minutes is not None for g in goals)
                    and not chunk.mandatory
                ),
            )
        )
    return candidates


def detailed_coverage_minimum(
    candidates, remaining_slots, already_scheduled, mandatory_placements=(), fixed_items=(),
    study_targets=None,
):
    """Prove a lower bound on distinct targets that fit alongside mandatory work."""
    required = {c.target_id for c in candidates if c.required} | set(already_scheduled)
    first_optional = {}
    for candidate in candidates:
        if candidate.target_id not in required:
            first_optional.setdefault(candidate.target_id, candidate)

    # Place the smallest real work unit for each uncovered target. A successful
    # placement is a witness, so a fragmented or full calendar never forces
    # additional work that cannot fit.
    choices = []
    for candidate in first_optional.values():
        chunk = candidate.chunk
        assert chunk is not None
        amount = 1 if candidate.range_start is not None else min(10, candidate.amount)
        estimated = amount * candidate.minutes_per_unit
        changes = {
            "estimated_minutes": estimated,
            "scheduled_duration_minutes": scheduled_duration_minutes(estimated),
        }
        if candidate.range_start is not None:
            changes["range_end"] = candidate.range_start + amount - 1
        else:
            changes["theme_minute_end"] = chunk.theme_minute_start + amount
        choices.append(replace(chunk, **changes))
    slots = list(remaining_slots)
    count = len(required - set(already_scheduled))
    engine = PlacementEngine()
    timeline = fixed_study_intervals(fixed_items) + [
        placement_interval(placement) for placement in mandatory_placements
    ]
    if not valid_study_timeline(timeline):
        # The mandatory-only witness used by the legacy scheduler did not
        # reserve recovery. Do not claim additional target coverage from it.
        return count
    budgets = dict(study_targets) if study_targets is not None else None
    if budgets is not None:
        for placement in mandatory_placements:
            day = to_jst(placement.start_at).date()
            budgets[day] -= placement.chunk.scheduled_duration_minutes
    # Larger indivisible units get first access to the longer free slots.
    for chunk in sorted(choices, key=lambda c: (-c.scheduled_duration_minutes, c.study_target_id)):
        for slot in sorted(slots, key=lambda slot: slot.start_at):
            day = to_jst(slot.start_at).date()
            if budgets is not None and (
                budgets[day] <= 0 or
                (chunk.scheduled_duration_minutes > budgets[day] and chunk.range_start is None)
            ):
                continue
            outcome = engine.place_chunk(chunk=chunk, free_slots=(slot,), prefer_new_study_day=False)
            if outcome.placement is None:
                continue
            interval = placement_interval(outcome.placement)
            if not valid_study_timeline([*timeline, interval]):
                # Try the smallest representable gap as a feasibility witness.
                # The actual generated plan still uses the AI's break duration.
                outcome = engine.place_chunk(
                    chunk=chunk, free_slots=(slot,),
                    additional_not_before=interval.start_at + timedelta(minutes=MIN_BREAK_MINUTES),
                    prefer_new_study_day=False,
                )
                if outcome.placement is None:
                    continue
                interval = placement_interval(outcome.placement)
                if not valid_study_timeline([*timeline, interval]):
                    continue
            count += 1
            if budgets is not None:
                budgets[day] -= chunk.scheduled_duration_minutes
            timeline.append(interval)
            slots.remove(slot)
            slots.extend(outcome.remaining_slots)
            break
    return count


def daily_coverage_minimum(candidates, days, daily_target):
    """Reserve optional work only when required work can fit the soft target."""
    required = {c.target_id for c in candidates if c.required}
    if daily_target is None:
        return len({c.target_id for c in candidates})
    remaining = dict(daily_target) if isinstance(daily_target, dict) else {day: daily_target for day in days}
    for candidate in sorted((c for c in candidates if c.required), key=lambda c: c.deadline):
        quantity = candidate.amount
        for day in days:
            if day > candidate.deadline or not quantity:
                break
            fit = min(quantity, math.floor(remaining[day] / candidate.minutes_per_unit + 1e-9))
            if math.ceil(fit * candidate.minutes_per_unit) > remaining[day]:
                fit -= 1
            remaining[day] -= math.ceil(fit * candidate.minutes_per_unit)
            quantity -= fit
        if quantity:
            # Deadline overload is handled separately by the daily validator.
            return len(required)
    first_optional = {}
    for candidate in candidates:
        if candidate.target_id not in required:
            first_optional.setdefault(candidate.target_id, candidate)
    count = len(required)
    for candidate in sorted(first_optional.values(), key=lambda c: -c.minutes_per_unit):
        amount = 1 if candidate.range_start is not None else min(10, candidate.amount)
        minutes = math.ceil(amount * candidate.minutes_per_unit)
        for day in days:
            if (candidate.deadline is None or day <= candidate.deadline) and remaining[day] >= minutes:
                remaining[day] -= minutes
                count += 1
                break
    return count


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


def daily_workload_witness(
    candidates, study_targets: dict[date, int], *, earliest_by_target=None,
) -> WorkloadRequirement:
    """Only enforce workload that can be assigned within the day references."""
    days = tuple(study_targets)
    loads = dict.fromkeys(days, 0)
    used_by_target = defaultdict(int)
    last_day = dict(earliest_by_target or {})
    required = sorted((c for c in candidates if c.required), key=lambda c: (c.deadline, c.id))
    recurring = any(c.recurring for c in candidates)
    # Schedule deadline work first. If the normal budget is insufficient, the
    # existing deadline-overload validator remains authoritative.
    for c in required:
        remaining = c.amount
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
                loads[day] += minutes
                used_by_target[c.target_id] += minutes
                last_day[c.target_id] = day
                remaining -= quantity
        if remaining:
            return WorkloadRequirement(study_targets, {}, 0)

    queues = defaultdict(deque)
    for c in candidates:
        if not c.required:
            queues[c.target_id].append((c, c.amount))
    for day in days:
        while loads[day] < study_targets[day]:
            available = study_targets[day] - loads[day]
            progress = False
            for target_id in sorted(queues, key=lambda t: (used_by_target[t], t)):
                if not queues[target_id] or day < last_day.get(target_id, days[0]):
                    continue
                c, remaining = queues[target_id][0]
                if c.deadline is not None and day > c.deadline:
                    continue
                limit = max(MAX_CONTINUOUS_STUDY_MINUTES, math.ceil(c.minutes_per_unit))
                quantity = _fit_quantity(c, remaining, min(available, limit), detailed=False)
                if not quantity:
                    continue
                minutes = math.ceil(quantity * c.minutes_per_unit)
                loads[day] += minutes
                used_by_target[target_id] += minutes
                queues[target_id].popleft()
                if quantity < remaining:
                    queues[target_id].appendleft((c, remaining - quantity))
                progress = True
                break
            if not progress:
                break
    return WorkloadRequirement.from_witness(study_targets, loads, recurring=recurring)


def detailed_workload_witness(
    candidates, study_targets: dict[date, int], remaining_slots,
    mandatory_placements=(), fixed_items=(),
) -> WorkloadRequirement:
    """Construct a conservative rest-aware workload using actual free windows."""
    fixed = fixed_study_intervals(fixed_items)
    timeline = fixed + [placement_interval(p) for p in mandatory_placements]
    if not valid_study_timeline(timeline):
        return WorkloadRequirement(study_targets, {}, 0)
    loads = dict.fromkeys(study_targets, 0)
    used_by_target = defaultdict(int)
    cursor = {}
    for placement in mandatory_placements:
        day = to_jst(placement.start_at).date()
        target_id = placement.chunk.study_target_id
        minutes = placement.chunk.scheduled_duration_minutes
        loads[day] += minutes
        used_by_target[target_id] += minutes
        cursor[target_id] = max(cursor.get(target_id, placement.end_at), placement.end_at)
    for item in fixed_items:
        used_by_target[item.study_target_id] += item.planned_minutes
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
        if not c.required:
            queues[c.target_id].append((c, 0))
    engine = PlacementEngine()
    for day, goal in study_targets.items():
        while loads[day] < goal:
            progress = False
            for target_id in sorted(queues, key=lambda t: (used_by_target[t], t)):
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
                    quantity = _fit_quantity(c, c.amount - offset, capacity, detailed=True)
                    if not quantity:
                        continue
                    estimate = quantity * c.minutes_per_unit
                    changes = {
                        "chunk_id": f"{chunk.chunk_id}:WITNESS:{offset}",
                        "estimated_minutes": estimate,
                        "scheduled_duration_minutes": scheduled_duration_minutes(estimate),
                    }
                    if c.range_start is not None:
                        changes.update(range_start=c.range_start + offset, range_end=c.range_start + offset + quantity - 1)
                    else:
                        changes.update(
                            theme_minute_start=chunk.theme_minute_start + offset,
                            theme_minute_end=chunk.theme_minute_start + offset + quantity,
                        )
                    optional_chunk = replace(chunk, **changes)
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
                    slots.remove(slot)
                    slots.extend(outcome.remaining_slots)
                    loads[day] += optional_chunk.scheduled_duration_minutes
                    used_by_target[target_id] += optional_chunk.scheduled_duration_minutes
                    cursor[target_id] = outcome.placement.end_at
                    queues[target_id].popleft()
                    if offset + quantity < c.amount:
                        queues[target_id].appendleft((c, offset + quantity))
                    progress = True
                    break
                if progress:
                    break
            if not progress:
                break
    return WorkloadRequirement.from_witness(
        study_targets, loads, recurring=any(c.recurring for c in candidates),
        recovery_slack=recovery_slack,
    )


def validate_detailed_workload(placements, workload: WorkloadRequirement) -> None:
    loads = defaultdict(int)
    for placement in placements:
        loads[to_jst(placement.start_at).date()] += placement.chunk.scheduled_duration_minutes
    workload.validate(loads)
    # A registered indivisible material unit may cross the reference, but
    # avoid filling further discretionary time once the reference is met.
    for day, goal in workload.targets.items():
        if loads[day] <= goal:
            continue
        entries = [p for p in placements if to_jst(p.start_at).date() == day]
        optional = [p for p in entries if not p.chunk.mandatory]
        if not optional and not any(p.review_minutes for p in entries):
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


def validate_target_coverage(output, minimum, already_scheduled=()):
    included = {row.study_target_id for row in output.allocations} - set(already_scheduled)
    if len(included) < minimum:
        raise AITargetCoverageError(len(included), minimum)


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
    minimum_distinct_targets=0,
    already_scheduled_target_ids=(),
    fixed_items=(),
    workload: WorkloadRequirement | None = None,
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
        "minimum_distinct_targets": minimum_distinct_targets,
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
                "title": t.title[:120],
                "next_position": t.next_position,
                "registered_ranges": [
                    [r.start_position, r.end_position] for r in t.ranges
                ],
                "theme_completed_minutes": (completed or {}).get(t.id, 0),
            }
            for t in targets
        ],
        "policies": [
            {
                "id": p.study_target_id,
                "purpose": p.purpose[:120],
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
        previous_day = row.day
        if used[candidate.id] + row.amount > candidate.amount:
            raise AIOutputInvalidError("candidate amount exceeds remaining work")
        # A later material range may never skip earlier new work.
        if candidate.range_start is not None:
            for predecessor in by_target[candidate.target_id]:
                if predecessor.id == candidate.id:
                    break
                if used[predecessor.id] != predecessor.amount:
                    raise AIOutputInvalidError("material sequence has a gap")
        offset = used[candidate.id]
        used[candidate.id] += row.amount
        yield row, candidate, offset, _reason(row, candidate)
    if any(c.required and used[c.id] != c.amount for c in candidates):
        raise AIOutputInvalidError("required work is missing")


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
        c.amount * max(0, math.ceil(c.minutes_per_unit) - daily_target)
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
                "Continuous study is too long. Split divisible work into shorter rows and choose "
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
            )
        )
        loads[row.day] += minutes
        sequences[row.day] += 1
        optional[row.day] += minutes if not candidate.required else row.review_minutes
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
        caps = {day: daily_target for day in days}
    else:
        caps = None
    if caps is not None:
        overloaded = [day for day in days if loads[day] > caps[day]]
        if any(optional[day] for day in overloaded):
            raise AIOutputInvalidError("optional work or review exceeds daily study target")
        required_excess = max(
            [0] + [
                math.ceil(sum(c.amount * c.minutes_per_unit for c in candidates
                              if c.required and c.deadline <= day))
                - sum(caps[d] for d in days if d <= day)
                for day in days
            ]
        )
        indivisible_excess = sum(
            c.amount * max(0, math.ceil(c.minutes_per_unit) - max(caps[d] for d in days if d <= c.deadline))
            for c in candidates if c.required and c.range_start is not None
        )
        excess = sum(loads[day] - caps[day] for day in overloaded)
        if daily_target is not None and excess > max(required_excess, indivisible_excess) and not _proven_minimal_overload(
            candidates, days, caps, excess
        ):
            raise AIOutputInvalidError("daily target overload is not necessary for deadlines")
        if workload is not None and workload.minimum_total == 0 and required_loads:
            # The normal budget could not contain the mandatory work. Check
            # what can still fit once the AI has assigned that deadline work.
            residual = {day: max(0, caps[day] - required_loads[day]) for day in days}
            remaining = daily_workload_witness(
                [c for c in candidates if not c.required], residual,
                earliest_by_target=last_required_day,
            )
            remaining.validate(optional)
        tasks = [
            replace(
                task,
                reason=f"{task.reason} この日は締切に必要な作業のため、日次目安{caps[task.study_date]}分に対して{loads[task.study_date]}分を予定した。",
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
        chunk = candidate.chunk
        assert chunk is not None
        if offset or row.amount != candidate.amount:
            estimated = row.amount * candidate.minutes_per_unit
            changes = dict(
                chunk_id=f"{chunk.chunk_id}:DAY:{offset}",
                estimated_minutes=estimated,
                scheduled_duration_minutes=scheduled_duration_minutes(estimated),
            )
            if chunk.kind == StudyTargetKind.MATERIAL:
                changes.update(
                    range_start=chunk.range_start + offset,
                    range_end=chunk.range_start + offset + row.amount - 1,
                )
            else:
                changes.update(
                    theme_minute_start=chunk.theme_minute_start + offset,
                    theme_minute_end=chunk.theme_minute_start + offset + row.amount,
                )
            chunk = replace(chunk, **changes)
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
                    "The selected study duration plus break cannot fit the available slot. "
                    "Choose another day/order or reduce optional workload while retaining recovery."
                )
            raise AIPlacementInvalidError(
                "selected day/order cannot fit the available slots"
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
