
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from domain.enums import PlanningTimeMode
from domain.models import Plan, PlanItem
from domain.plan_item_grouping import scheduled_remainder_sources
from domain.time_rules import ensure_aware
from planning.free_slot_builder import FreeSlotBuilder
from repositories.availability_repository import AvailabilityRepository
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository


@dataclass(frozen=True)
class PlanVersionStatus:
    current_version: int
    active_plan: Plan | None
    next_plan: Plan | None
    future_plans: tuple[Plan, ...] = ()
    latest_saved_id: int = 0

    @property
    def unreflected_changes(self) -> bool:
        latest = self.future_plans[-1] if self.future_plans else self.next_plan or self.active_plan
        return latest is not None and latest.source_planning_data_version != self.current_version

    @property
    def active_has_changes(self) -> bool:
        return (
            self.active_plan is not None
            and self.active_plan.source_planning_data_version
            != self.current_version
        )

    @property
    def next_has_changes(self) -> bool:
        return (
            self.next_plan is not None
            and self.next_plan.source_planning_data_version
            != self.current_version
        )


class PlanVersionStatusService:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = db_path
        self._participants = ParticipantRepository(db_path)
        self._plans = PlanRepository(db_path)

    def get_status(
        self,
        *,
        participant_id: str,
        now: datetime,
    ) -> PlanVersionStatus:
        ensure_aware(now)

        current_version = (
            self._participants.get_planning_data_version(
                participant_id
            )
        )

        if current_version is None:
            raise ValueError(
                "参加者情報が見つかりません。"
            )

        plans = self._plans.list_by_participant(
            participant_id,
            include_cleared=False,
        )

        # PlanResolverの選択規則に合わせる。
        # 開始済みPlanのうち、最大version_noを選ぶ。
        started = [
            plan
            for plan in plans
            if plan.effective_from <= now
        ]

        latest_started = max(
            started,
            key=lambda plan: plan.version_no,
            default=None,
        )

        # 期限切れの場合、古いPlanへ戻らない。
        active_plan = (
            latest_started
            if (
                latest_started is not None
                and now < latest_started.horizon_end
            )
            else None
        )

        # 次に有効となり得る未来Planも確認する。
        latest_started_version = (
            latest_started.version_no
            if latest_started is not None
            else 0
        )

        future_candidates = [
            plan
            for plan in plans
            if (
                plan.effective_from > now
                and plan.version_no > latest_started_version
            )
        ]

        # A future plan is only applicable if a newer version will not already
        # have started by then. At the same start time, the highest version wins.
        future_plans: list[Plan] = []
        selected_version = latest_started_version
        for candidate in sorted(
            future_candidates,
            key=lambda plan: (plan.effective_from, -plan.version_no),
        ):
            if candidate.version_no > selected_version:
                future_plans.append(candidate)
                selected_version = candidate.version_no

        return PlanVersionStatus(
            current_version=current_version,
            active_plan=active_plan,
            next_plan=future_plans[0] if future_plans else None,
            future_plans=tuple(future_plans),
            latest_saved_id=max((plan.id for plan in plans), default=0),
        )

    def list_time_conflicts(
        self, *, participant_id: str, now: datetime, status: PlanVersionStatus
    ) -> dict[int, list[PlanItem]]:
        """Find future, applicable schedules outside the current detailed time settings."""
        settings = self._participants.get_time_settings(participant_id)
        if settings is None or settings.mode != PlanningTimeMode.DETAILED:
            return {}
        availability = AvailabilityRepository(self._db_path)
        targets = StudyTargetRepository(self._db_path).list_active_by_participant(participant_id)
        active_ids = {target.id for target in targets}
        weekly = availability.list_available_times(participant_id)
        extra = availability.list_extra_available_times(participant_id)
        busy = availability.list_busy_events(participant_id)
        results = StudyResultRepository(self._db_path)
        plans = [plan for plan in (status.active_plan, *status.future_plans) if plan is not None]
        conflicts = {}
        for index, plan in enumerate(plans):
            if plan.time_mode != PlanningTimeMode.DETAILED:
                continue
            cutoff = plans[index + 1].effective_from if index + 1 < len(plans) else plan.horizon_end
            items = self._plans.list_items(participant_id=participant_id, plan_id=plan.id)
            recorded = results.list_plan_results(participant_id=participant_id, plan_id=plan.id)
            moved = scheduled_remainder_sources(items)
            future = [
                item for item in items
                if not item.is_cancelled and item.id not in recorded and item.id not in moved
                and item.study_target_id in active_ids and item.start_at is not None
                and max(now, plan.effective_from) <= item.start_at < cutoff
                and item.end_at <= plan.horizon_end
            ]
            if not future:
                continue
            slots = FreeSlotBuilder().build(
                window_start=plan.effective_from,
                window_end=plan.horizon_end,
                weekly_available_times=weekly, extra_available_times=extra,
                busy_events=busy, fixed_plan_items=[],
            )
            blocked = [
                item for item in future
                if not any(slot.start_at <= item.start_at and item.end_at <= slot.end_at for slot in slots)
            ]
            if blocked:
                conflicts[plan.id] = blocked
        return conflicts
