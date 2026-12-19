"""Scheduling safeguards for study sessions with room for recovery."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from domain.models import PlanItem
from planning.free_slot_builder import FreeSlot
from planning.placement_engine import ScheduledChunk
from planning.work_chunk_builder import TIME_GRID_MINUTES

# A conservative scheduling guardrail, not a scientifically established optimal
# attention span. The AI chooses where and how long to pause within this limit.
MAX_CONTINUOUS_STUDY_MINUTES = 60
MIN_BREAK_MINUTES = TIME_GRID_MINUTES


@dataclass(frozen=True)
class StudyInterval:
    start_at: datetime
    end_at: datetime
    fixed: bool = False
    long_indivisible: bool = False

    @property
    def minutes(self) -> int:
        return int((self.end_at - self.start_at).total_seconds() // 60)


def fixed_study_intervals(items: Sequence[PlanItem]) -> list[StudyInterval]:
    return [
        StudyInterval(item.start_at, item.end_at, fixed=True)
        for item in items
        if not item.is_cancelled and item.start_at is not None and item.end_at is not None
    ]


def placement_interval(placement: ScheduledChunk) -> StudyInterval:
    chunk = placement.chunk
    # Some registered material units take longer than the guardrail. They
    # remain intact, with recovery space before and after adjoining work.
    long_indivisible = (
        chunk.range_start is not None
        and chunk.range_start == chunk.range_end
        and chunk.estimated_minutes > MAX_CONTINUOUS_STUDY_MINUTES
        and placement.review_minutes == 0
    )
    return StudyInterval(
        placement.start_at, placement.end_at, long_indivisible=long_indivisible
    )


def valid_study_timeline(intervals: Sequence[StudyInterval]) -> bool:
    """Check actual gaps, including fixed study sessions and midnight crossings."""
    run: list[StudyInterval] = []
    minutes = 0
    for interval in sorted(intervals, key=lambda item: item.start_at):
        if run and interval.start_at - run[-1].end_at >= timedelta(minutes=MIN_BREAK_MINUTES):
            run = []
            minutes = 0
        run.append(interval)
        minutes += interval.minutes
        if minutes > MAX_CONTINUOUS_STUDY_MINUTES:
            if all(item.fixed for item in run):
                continue
            if len(run) == 1 and interval.long_indivisible:
                continue
            return False
    return True


def maximum_study_minutes(slot_minutes: int) -> int:
    """Optimistic capacity with the smallest representable recovery gap."""
    cycle = MAX_CONTINUOUS_STUDY_MINUTES + MIN_BREAK_MINUTES
    full_cycles, rest = divmod(slot_minutes, cycle)
    return full_cycles * MAX_CONTINUOUS_STUDY_MINUTES + min(rest, MAX_CONTINUOUS_STUDY_MINUTES)


def recovery_witness_slots(
    free_slots: Sequence[FreeSlot], fixed: Sequence[StudyInterval],
) -> tuple[FreeSlot, ...]:
    """A conservative, minimal-break partition used only to prove feasibility."""
    result = []
    gap = timedelta(minutes=MIN_BREAK_MINUTES)
    maximum = timedelta(minutes=MAX_CONTINUOUS_STUDY_MINUTES)
    for slot in free_slots:
        start, end = slot.start_at, slot.end_at
        for interval in fixed:
            if interval.end_at <= start < interval.end_at + gap:
                start = interval.end_at + gap
            if interval.start_at - gap < end <= interval.start_at:
                end = interval.start_at - gap
        while start < end:
            study_end = min(start + maximum, end)
            result.append(FreeSlot(start, study_end))
            start = study_end + gap
    return tuple(result)
