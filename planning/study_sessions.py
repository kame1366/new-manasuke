"""Constraints for explicitly configured range-free study sessions."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from domain.enums import StudyTargetKind
from domain.errors import DomainValidationError
from domain.study_cadence import StudyFrequency, StudyPattern


@dataclass(frozen=True)
class SessionWindow:
    days: tuple[date, ...]
    count: int
    required: bool


def uses_sessions(target) -> bool:
    return target.cadence is not None and (
        target.kind == StudyTargetKind.THEME or target.cadence.pattern == StudyPattern.REPEAT
    )


def cycle_ranges(target, completed, maximum_cycles):
    """Yield the ordered, still-unrecorded runs of each possible study cycle."""
    last_recorded_cycle = max(completed, default=0)
    registered_ranges = sorted(target.ranges, key=lambda item: item.sequence_no)
    first_span = next(
        (index for index, item in enumerate(registered_ranges)
         if item.start_position <= target.next_position <= item.end_position),
        None,
    )
    if first_span is None:
        if not registered_ranges or target.next_position != registered_ranges[-1].end_position + 1:
            raise DomainValidationError("Registered progress falls outside the learning range")
        first_span = len(registered_ranges)
    future_cycles = 0
    cycle = 1
    while future_cycles < maximum_cycles:
        runs = []
        spans = registered_ranges[first_span:] if cycle == 1 else registered_ranges
        confirmed = completed.get(cycle, ())
        if cycle == 1:
            confirmed = (*confirmed, *target.independently_completed)
        for index, registered in enumerate(spans):
            start = registered.start_position
            if cycle == 1 and index == 0:
                start = target.next_position
            for first, last in sorted(confirmed):
                if start > registered.end_position or first > registered.end_position:
                    break
                if last < start:
                    continue
                if first > start:
                    runs.append((start, first - 1))
                start = last + 1
            if start <= registered.end_position:
                runs.append((start, registered.end_position))
        for first, last in runs:
            yield cycle, first, last
        if runs and cycle >= last_recorded_cycle:
            future_cycles += 1
        cycle += 1


def session_windows(target, days, worked, eligible):
    """Return session quotas and dates, with JST calendar weeks starting Monday."""
    cadence = target.cadence
    if cadence.pattern == StudyPattern.UNCONFIRMED:
        return ()
    if target.completed_at:
        return ()
    available = tuple(day for day in days if day in eligible and day not in worked
                      and (target.deadline_date is None or day <= target.deadline_date))
    if cadence.pattern == StudyPattern.FINISH:
        remaining = max(1, (cadence.count or 1) - len(worked))
        if target.deadline_date is None or target.deadline_date > days[-1]:
            remaining = min(remaining, len(available)) if available else 1
        return (SessionWindow(available, remaining, True),)
    if target.deadline_date is not None and target.deadline_date < days[0]:
        return ()
    frequency = cadence.frequency
    if frequency in (StudyFrequency.DAILY, StudyFrequency.WEEKDAYS):
        return tuple(
            SessionWindow((day,) if day in available else (), 1, True)
            for day in days if day not in worked
            and (target.deadline_date is None or day <= target.deadline_date)
            and (frequency == StudyFrequency.DAILY or day.weekday() in cadence.weekdays)
        )
    if frequency == StudyFrequency.WEEKLY:
        weeks = defaultdict(list)
        for day in days:
            if target.deadline_date is None or day <= target.deadline_date:
                weeks[day - timedelta(days=day.weekday())].append(day)
        windows = []
        for monday, week_days in weeks.items():
            recorded = sum(monday <= day < monday + timedelta(days=7) for day in worked)
            # The horizon can contain parts of two weeks. Never shift a quota
            # from one week to the other, or place sessions on elapsed dates.
            remaining = min(len(week_days), max(0, cadence.count - recorded))
            if remaining:
                windows.append(SessionWindow(tuple(d for d in week_days if d in available), remaining, True))
        return tuple(windows)
    if not available and any(day in worked for day in days):
        return ()
    return (SessionWindow(available, len(available) or 1, False),)
