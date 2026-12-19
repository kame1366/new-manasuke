"""Summarize the same effective plan rows shown on the seven-day schedule."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from domain.models import Plan, PlanItem, StudyTarget
from domain.plan_item_grouping import scheduled_remainder_sources
from domain.time_rules import to_jst


@dataclass(frozen=True)
class TargetScheduleSummary:
    count: int
    dates: tuple[date, ...]
    cancelled_count: int


def visible_plan_items(plan: Plan, items: Sequence[PlanItem]) -> list[PlanItem]:
    plan_items = [item for item in items if item.plan_id == plan.id]
    moved_sources = scheduled_remainder_sources(plan_items)
    first = to_jst(plan.effective_from).date()
    last = to_jst(plan.horizon_end - timedelta(microseconds=1)).date()
    return [item for item in plan_items if item.id not in moved_sources and (
        first <= item.study_date <= last if item.study_date is not None
        else plan.effective_from <= item.start_at < item.end_at <= plan.horizon_end
    )]


def summarize_plan_targets(items: Sequence[PlanItem]) -> dict[int, TargetScheduleSummary]:
    dates = defaultdict(list)
    cancelled = Counter()
    for item in items:
        if item.is_cancelled:
            cancelled[item.study_target_id] += 1
        else:
            dates[item.study_target_id].append(item.study_date or to_jst(item.start_at).date())
    return {target_id: TargetScheduleSummary(len(dates[target_id]), tuple(sorted(set(dates[target_id]))), cancelled[target_id])
            for target_id in dates.keys() | cancelled.keys()}


def display_target_names(targets: Sequence[StudyTarget]) -> dict[int, str]:
    counts = Counter(target.title for target in targets)
    return {target.id: (f"{target.title}（ID {target.id}）" if counts[target.title] > 1 else target.title)
            for target in targets}
