"""Translate AI day/quantity decisions into concrete, validated plan work."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta

from ai.day_planning_models import DayAllocation, DayPlanningOutput
from ai.errors import AIOutputInvalidError, AIPlacementInvalidError
from domain.enums import StudyTargetKind
from domain.models import Goal, StudyTarget
from domain.time_rules import to_jst
from planning.daily_plan_allocator import DailyPlanTask, _goal_deadline_date
from planning.placement_engine import PlacementEngine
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
                deadlines = [
                    _goal_deadline_date(goal_by_id[g])
                    for segment in target_segments
                    if segment.range_start <= position <= segment.range_end
                    for g in segment.required_by_goal_ids
                ]
                if target.deadline_date is not None:
                    deadlines.append(target.deadline_date)
                deadline = min(deadlines, default=None)
                if (
                    groups
                    and groups[-1][1] + 1 == position
                    and groups[-1][2] == deadline
                ):
                    groups[-1] = (groups[-1][0], position, deadline)
                else:
                    groups.append((position, position, deadline))
            work = [
                (
                    first,
                    last - first + 1,
                    float(target.estimated_minutes_per_unit),
                    deadline,
                )
                for first, last, deadline in groups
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
                work.append(
                    (None, segment.theme_minutes, 1.0, min(deadlines, default=None))
                )
        for first, amount, minutes_per_unit, deadline in work:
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
            )
        )
    return candidates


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
):
    return {
        "mode": mode.value,
        "days": [day.isoformat() for day in days],
        "daily_target_minutes": daily_target,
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
        "candidates": [c.payload() for c in candidates],
        "free_slots": [[s.start_at.isoformat(), s.end_at.isoformat()] for s in slots],
    }


def _reason(row: DayAllocation, candidate: Candidate) -> str:
    if row.reason in {"deadline", "early"}:
        if candidate.actual_deadline is None or (
            row.reason == "early" and row.day >= candidate.actual_deadline
        ):
            raise AIOutputInvalidError("deadline reason does not match candidate/date")
        deadline = candidate.actual_deadline.strftime("%m/%d")
        if row.day > candidate.actual_deadline:
            return f"{deadline}の締切に間に合わない残り作業を進めるため。"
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


def allocate_daily(output, candidates, days, targets, daily_target, completed):
    target_map = {t.id: t for t in targets}
    previous = {}
    tasks = []
    loads = defaultdict(int)
    sequences = defaultdict(int)
    optional = defaultdict(int)
    for row, candidate, offset, reason in validate_rows(output, candidates, days):
        description = _review(row, candidate, target_map, previous, completed)
        minutes = (
            math.ceil(row.amount * candidate.minutes_per_unit) + row.review_minutes
        )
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
    if candidates and not tasks:
        raise AIOutputInvalidError("no work allocated")
    if daily_target is None:
        allocated = defaultdict(int)
        for row in output.allocations:
            allocated[row.candidate_id] += row.amount
        if any(allocated[c.id] != c.amount for c in candidates):
            raise AIOutputInvalidError(
                "unspecified mode must allocate all remaining candidate work"
            )
    if daily_target is not None:
        overloaded = [d for d in days if loads[d] > daily_target]
        if any(optional[d] for d in overloaded):
            raise AIOutputInvalidError("optional work or review exceeds daily target")
        # Only accept overload that is necessary for deadline work. Cumulative
        # required work gives a lower bound even when deadlines compete.
        required_excess = max(
            [0]
            + [
                math.ceil(
                    sum(
                        c.amount * c.minutes_per_unit
                        for c in candidates
                        if c.required and c.deadline <= d
                    )
                )
                - (i + 1) * daily_target
                for i, d in enumerate(days)
            ]
        )
        # An individual unit may itself exceed the daily target.
        indivisible_excess = sum(
            c.amount * max(0, math.ceil(c.minutes_per_unit) - daily_target)
            for c in candidates
            if c.required and c.range_start is not None
        )
        excess = sum(loads[d] - daily_target for d in overloaded)
        if excess > max(
            required_excess, indivisible_excess
        ) and not _proven_minimal_overload(candidates, days, daily_target, excess):
            raise AIOutputInvalidError(
                "daily target overload is not necessary for deadlines"
            )
        tasks = [
            replace(
                task,
                reason=f"{task.reason} この日は締切に必要な作業のため、日次目安{daily_target}分に対して{loads[task.study_date]}分を予定した。",
            )
            if task.study_date in overloaded
            else task
            for task in tasks
        ]
    return tuple(tasks)


def _proven_minimal_overload(candidates, days, target, excess):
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
            over = sum(max(0, load - target) for load in current)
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
                    max(0, value - target) for value in updated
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


def place_detailed(output, candidates, days, targets, slots, completed):
    target_map = {t.id: t for t in targets}
    previous = {}
    placements = []
    remaining = tuple(slots)
    cursor = None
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
        day_slots = tuple(s for s in remaining if to_jst(s.start_at).date() == row.day)
        outcome = engine.place_chunk(
            chunk=chunk,
            free_slots=day_slots,
            additional_not_before=cursor,
            prefer_new_study_day=False,
        )
        if outcome.placement is None:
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
        remaining = (
            tuple(s for s in remaining if to_jst(s.start_at).date() != row.day)
            + outcome.remaining_slots
        )
        previous[candidate.id] = (
            candidate.target_id,
            row.day,
            f"{chunk.range_start}〜{chunk.range_end}"
            if chunk.range_start is not None
            else "先行予定で扱った内容",
        )
    return tuple(placements)
