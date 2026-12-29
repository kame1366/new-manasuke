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
    PlanningTimeMode.DETAILED: "時間帯まで決める",
    PlanningTimeMode.DAILY_TARGET: "1日の勉強時間を指定する",
    PlanningTimeMode.UNSPECIFIED: "時間を指定せずに計画を作る",
}
TIME_MODE_EXAMPLES = {
    PlanningTimeMode.DETAILED: (
        "曜日と時間帯を指定",
        "月曜 17:00〜17:30 数学 p.20〜25／17:30〜18:00 英単語 1〜30番",
    ),
    PlanningTimeMode.DAILY_TARGET: (
        "平日・休日の1日の目安を指定",
        "月曜（目安60分） 数学 p.20〜25／英単語 1〜30番",
    ),
    PlanningTimeMode.UNSPECIFIED: (
        "勉強する内容を日ごとに割り当て",
        "月曜 数学 p.20〜25／英単語 1〜30番",
    ),
}
UNREFLECTED_CHANGES = "変更内容が計画に反映されていません"
REVIEW_CHANGED_PLAN = "変更を反映して計画を作り直す"
WEEKLY_TIME_LABEL = "毎週の時間帯"
WEEKDAY_TARGET_LABEL = "平日の1日の勉強時間（分）"
WEEKEND_TARGET_LABEL = "休日（土日）の1日の勉強時間（分）"
SAVE_TIME_MODE_LABEL = "変更を保存"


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
