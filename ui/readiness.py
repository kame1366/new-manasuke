from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from domain.enums import AttemptStage, PlanningTimeMode
from domain.models import (
    AvailableTime,
    ExtraAvailableTime,
    PlanGenerationAttempt,
    PlanItem,
    StudyTarget,
)
from domain.plan_item_grouping import scheduled_remainder_sources
from domain.time_rules import to_jst
from services.remaining_study_service import study_date

TIME_MODE_LABELS = {
    PlanningTimeMode.DETAILED: "ちゃんと時間を設定する",
    PlanningTimeMode.DAILY_TARGET: "1日何時間勉強するかだけ指定する",
    PlanningTimeMode.UNSPECIFIED: "時間について何も聞かない",
}
WEEKDAY_TARGET_LABEL = "平日の学習目安（分）"
WEEKEND_TARGET_LABEL = "休日（土日）の学習目安（分）"
SAVE_TIME_MODE_LABEL = "時間設定を保存"


def has_available_time(
    weekly_times: Sequence[AvailableTime],
    extra_times: Iterable[ExtraAvailableTime],
    *,
    now: datetime,
) -> bool:
    return bool(weekly_times) or any(event.end_at > now for event in extra_times)


def visible_attempt(
    attempt: PlanGenerationAttempt | None, *, now: datetime
) -> PlanGenerationAttempt | None:
    if (
        attempt is not None
        and attempt.stage != AttemptStage.AWAITING_GOAL_DECISION
        and now - attempt.updated_at >= timedelta(minutes=30)
    ):
        return None
    return attempt


def visible_today_items(
    items: Iterable[PlanItem], targets: Iterable[StudyTarget], *, now: datetime
) -> list[PlanItem]:
    active_ids = {target.id for target in targets if target.archived_at is None}
    today = to_jst(now).date()
    items = list(items)
    moved_sources = scheduled_remainder_sources(items)
    return [
        item
        for item in items
        if not item.is_cancelled
        and item.id not in moved_sources
        and item.study_target_id in active_ids
        and study_date(item) == today
    ]


def missing_plan_setup(
    *, has_targets: bool, mode: PlanningTimeMode | None, has_time: bool
) -> tuple[str, ...]:
    missing = []
    if not has_targets:
        missing.append("targets")
    if mode is None:
        missing.append("mode")
    if mode == PlanningTimeMode.DETAILED and not has_time:
        missing.append("availability")
    return tuple(missing)
