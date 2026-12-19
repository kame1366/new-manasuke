"""A theme's cumulative finite goal and its ongoing study after achievement."""

from collections.abc import Sequence

from domain.errors import DomainValidationError
from domain.models import Goal, StudyTarget


def theme_time_goal_minutes(target: StudyTarget, goals: Sequence[Goal]) -> int | None:
    """Effective cumulative time goal, ignoring archived goals and overlap."""
    values = [goal.target_minutes for goal in goals if goal.study_target_id == target.id
              and goal.archived_at is None and goal.target_minutes is not None]
    if any(minutes < 0 for minutes in values):
        raise DomainValidationError("Goal target_minutes must be non-negative")
    return max(values, default=None)


def theme_remaining_minutes(target: StudyTarget, goals: Sequence[Goal], completed_minutes: int) -> int | None:
    """None means continuing study, zero means a finished finite time goal."""
    limit = theme_time_goal_minutes(target, goals)
    if limit is None:
        return None
    remaining = max(0, limit - completed_minutes)
    if remaining == 0 and target.continue_after_time_goal:
        return None
    return remaining


def theme_requires_actual_minutes(
    target: StudyTarget, goals: Sequence[Goal], completed_minutes: int, *, previous_minutes: int | None = None,
) -> bool:
    """Use recorded minutes, excluding the result being edited, for the decision.

    Legacy finite-only themes retain the time entry requirement. Once an
    opted-in theme has attained its goal, subsequent practice may be recorded
    without a time. Editing a result that contributed to the goal still needs
    its actual time if removing that result would leave a finite remainder.
    """
    limit = theme_time_goal_minutes(target, goals)
    return limit is not None and (
        not target.continue_after_time_goal or completed_minutes - (previous_minutes or 0) < limit
    )
