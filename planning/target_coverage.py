"""Weekly target eligibility and coverage shared by generation and display."""

from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum

from ai.errors import AITargetCoverageError
from domain.enums import StudyTargetKind
from domain.models import Goal, StudyTarget
from domain.study_cadence import StudyPattern
from domain.theme_work import theme_remaining_minutes


class TargetWorkState(StrEnum):
    REMAINING = "remaining"
    COMPLETED = "completed"
    ARCHIVED = "archived"
    INVALID = "invalid"


def target_work_state(
    target: StudyTarget, goals: Sequence[Goal], theme_completed: Mapping[int, int],
) -> TargetWorkState:
    if target.archived_at is not None:
        return TargetWorkState.ARCHIVED
    if target.completed_at is not None:
        return TargetWorkState.COMPLETED
    if target.cadence and target.cadence.pattern == StudyPattern.UNCONFIRMED:
        return TargetWorkState.INVALID
    if target.cadence and target.cadence.pattern == StudyPattern.REPEAT:
        return TargetWorkState.REMAINING
    if target.kind == StudyTargetKind.MATERIAL:
        if target.next_position is None:
            return TargetWorkState.INVALID
        ranges = sorted(target.ranges, key=lambda r: r.sequence_no)
        if any(r.start_position <= target.next_position <= r.end_position for r in ranges):
            if target.independently_completed and target.next_unfinished_position() is None:
                return TargetWorkState.COMPLETED
            return TargetWorkState.REMAINING
        if ranges and target.next_position == ranges[-1].end_position + 1:
            return TargetWorkState.COMPLETED
        return TargetWorkState.INVALID
    quantified = [g.target_minutes for g in goals if g.study_target_id == target.id
                  and g.archived_at is None and g.target_minutes is not None]
    if any(minutes < 0 for minutes in quantified):
        return TargetWorkState.INVALID
    if theme_remaining_minutes(target, goals, theme_completed.get(target.id, 0)) == 0:
        return TargetWorkState.COMPLETED
    return TargetWorkState.REMAINING


def required_target_ids(
    targets: Sequence[StudyTarget], goals: Sequence[Goal], theme_completed: Mapping[int, int],
) -> set[int]:
    # Derive eligibility from registered work, independently of candidate
    # construction and time-window filtering. Invalid input must not vanish.
    return {target.id for target in targets
            if target_work_state(target, goals, theme_completed) in (TargetWorkState.REMAINING, TargetWorkState.INVALID)}


def validate_covered_target_ids(required: Iterable[int], included: Iterable[int]) -> None:
    missing = set(required) - set(included)
    if missing:
        raise AITargetCoverageError(missing)
