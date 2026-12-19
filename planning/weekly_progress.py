"""Calculate the work due in the current week from the remaining deadline window."""

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from planning.ai_day_allocation import Candidate
from planning.work_chunk_builder import scheduled_duration_minutes


@dataclass(frozen=True)
class WeeklyProgress:
    target_id: int
    deadline: date
    remaining_amount: int
    weekly_amount: int
    current_minutes: int
    future_minutes: int

    def payload(self) -> dict:
        return {
            "target_id": self.target_id,
            "deadline": self.deadline.isoformat(),
            "remaining_amount_through_deadline": self.remaining_amount,
            "recommended_amount_this_week": self.weekly_amount,
            "available_study_minutes_this_week": self.current_minutes,
            "available_study_minutes_after_this_week_until_deadline": self.future_minutes,
        }


def calculate_weekly_progress(
    candidates: Sequence[Candidate], *, end: date, current_minutes: int,
    future_minutes_by_deadline: Mapping[date, int],
) -> dict[int, WeeklyProgress]:
    """Pace cumulative deadline work according to the share of available study time.

    Recalculate from confirmed remaining work on each generation. Multiple
    overlapping deadlines are cumulative, so an earlier prefix is counted once.
    """
    by_target = defaultdict(list)
    for candidate in candidates:
        by_target[candidate.target_id].append(candidate)

    result = {}
    for target_id, work in by_target.items():
        deadlines = sorted({c.actual_deadline for c in work if c.actual_deadline and c.actual_deadline > end})
        if not deadlines:
            continue
        due_this_week = sum(c.amount for c in work if c.actual_deadline and c.actual_deadline <= end)
        weekly_amount = max(1, due_this_week)
        for deadline in deadlines:
            remaining = sum(c.amount for c in work if c.actual_deadline and c.actual_deadline <= deadline)
            future = future_minutes_by_deadline[deadline]
            total = current_minutes + future
            proportional = (remaining * current_minutes + total - 1) // total if total else remaining
            # If the future window alone cannot accommodate the remaining
            # quantity, bring the necessary work forward into this week.
            unit_minutes = work[0].minutes_per_unit
            future_units = remaining if future >= remaining * unit_minutes else math.floor(future / unit_minutes + 1e-9)
            amount = max(weekly_amount, proportional, remaining - future_units)
            if target_id not in result or amount > weekly_amount:
                result[target_id] = WeeklyProgress(
                    target_id, deadline, remaining, amount, current_minutes, future,
                )
            weekly_amount = amount
    return result


def limit_weekly_candidates(
    candidates: Sequence[Candidate], progress: Mapping[int, WeeklyProgress], *,
    fixed_amounts: Mapping[int, int] | None = None,
    fixed_prefixes: Mapping[int, int] | None = None,
) -> list[Candidate]:
    """Offer only this week's paced prefix, preserving mandatory and fixed work."""
    fixed_amounts = fixed_amounts or {}
    fixed_prefixes = fixed_prefixes or {}
    mandatory = defaultdict(int)
    for candidate in candidates:
        if candidate.required:
            mandatory[candidate.target_id] += candidate.amount
    optional_remaining = {
        target_id: max(0, max(pace.weekly_amount, fixed_prefixes.get(target_id, 0))
                       - mandatory[target_id] - fixed_amounts.get(target_id, 0))
        for target_id, pace in progress.items()
    }
    result = []
    for candidate in candidates:
        if candidate.required or candidate.target_id not in optional_remaining:
            result.append(candidate)
            continue
        amount = min(candidate.amount, optional_remaining[candidate.target_id])
        optional_remaining[candidate.target_id] -= amount
        if amount == candidate.amount:
            result.append(candidate)
        elif amount:
            chunk = candidate.chunk
            if chunk is not None:
                estimate = amount * candidate.minutes_per_unit
                changes = {
                    "estimated_minutes": estimate,
                    "scheduled_duration_minutes": scheduled_duration_minutes(estimate),
                }
                if candidate.range_start is not None:
                    changes["range_end"] = candidate.range_start + amount - 1
                else:
                    changes["theme_minute_end"] = chunk.theme_minute_start + amount
                chunk = replace(chunk, **changes)
            result.append(replace(candidate, amount=amount, chunk=chunk))
    return result
