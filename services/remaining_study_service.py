from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from math import ceil
from pathlib import Path

from db.connection import transaction
from domain.enums import PlanItemOrigin, PlanningTimeMode, StudyResultStatus
from domain.models import (
    Goal,
    ParticipantTimeSettings,
    Plan,
    PlanItem,
    StudyResult,
    StudyTarget,
)
from domain.plan_item_grouping import plan_item_study_date as study_date
from domain.study_cadence import StudyPattern
from domain.time_rules import JST, ceil_to_5_minutes, floor_to_5_minutes, to_jst
from planning.free_slot_builder import FreeSlot, FreeSlotBuilder
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_item_lifecycle_repository import PlanItemLifecycleRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_item_lifecycle_service import PlanItemLifecycleService
from services.plan_version_status_service import PlanVersionStatusService


class RemainingStudyError(ValueError):
    """The recorded remainder cannot safely be placed in the selected plan."""


def remaining_work(
    item: PlanItem, target: StudyTarget, result: StudyResult
) -> PlanItem | None:
    if result.status == StudyResultStatus.COMPLETED:
        return None
    first, last = item.range_start, item.range_end
    minutes = item.planned_minutes - item.review_minutes
    description = None if item.review_minutes else item.work_description_for(target)
    if first is not None and last is not None:
        if result.actual_end_position is not None:
            first = result.actual_end_position + 1
        if first > last:
            return None
        assert item.range_start is not None
        minutes = ceil(minutes * (last - first + 1) / (last - item.range_start + 1))
    elif result.status == StudyResultStatus.PARTIAL:
        minutes = max(1, minutes - (result.actual_minutes or 0))
        work = description or target.title
        if not work.endswith("の続き"):
            description = f"{work}の続き"

    return replace(
        item,
        id=0,
        origin=PlanItemOrigin.USER_CREATED,
        carried_from_plan_item_id=item.id,
        planned_minutes=minutes,
        range_start=first,
        work_description=description,
        review_minutes=0,
    )


@dataclass(frozen=True)
class RequestedTime:
    start: time
    at_or_after: bool = False


@dataclass(frozen=True)
class RemainingPlanChange:
    participant_id: str
    plan: Plan
    next_plan: Plan | None
    version: int
    original: PlanItem
    original_result: StudyResult
    items_before: tuple[PlanItem, ...]
    recorded_ids: frozenset[int]
    today: date
    destination: date
    requested_time: RequestedTime | None
    split_after: int | None
    replacements: tuple[PlanItem, ...]
    target: StudyTarget
    deadlines: tuple[tuple[date, datetime | None], ...]
    exceeds_daily_target: bool
    after_goal_deadline: bool
    continue_target: bool = False


@dataclass(frozen=True)
class ScheduledPlanChange:
    participant_id: str
    version: int
    original: PlanItem
    replacement: PlanItem
    target: StudyTarget
    exceeds_daily_target: bool
    after_goal_deadline: bool
    additional_moves: tuple[tuple[PlanItem, PlanItem], ...] = ()


@dataclass(frozen=True)
class _RemainingContext:
    plan: Plan
    next_plan: Plan | None
    version: int
    original: PlanItem
    original_result: StudyResult | None
    target: StudyTarget
    work: PlanItem
    items: tuple[PlanItem, ...]
    recorded_ids: frozenset[int]
    today: date
    end: datetime
    goals: tuple[Goal, ...]
    best_effort_ids: set[int]
    time_settings: ParticipantTimeSettings | Plan

    @property
    def outstanding(self) -> list[PlanItem]:
        return [
            item
            for item in self.items
            if not item.is_cancelled and item.id not in self.recorded_ids
        ]


class RemainingStudyService:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._plans = PlanRepository(db_path)
        self._results = StudyResultRepository(db_path)

    def can_continue_today(
        self,
        *,
        participant_id: str,
        item_id: int,
        now: datetime,
        requested_time: RequestedTime | None = None,
    ) -> bool:
        context = self._context(participant_id, item_id, now)
        original = context.original
        if study_date(original) != context.today:
            return False
        if original.study_date is not None:
            return (
                self._place(participant_id, context, context.work, context.today, now)
                is not None
            )
        assert original.start_at is not None and original.end_at is not None
        return (
            self._place(
                participant_id,
                context,
                context.work,
                context.today,
                now,
                within=(original.start_at, original.end_at),
                requested_time=requested_time,
            )
            is not None
        )

    def propose(
        self,
        *,
        participant_id: str,
        item_id: int,
        now: datetime,
        destination: date | None = None,
        split_after: int | None = None,
        requested_time: RequestedTime | None = None,
        continue_target: bool = False,
    ) -> RemainingPlanChange:
        context = self._context(participant_id, item_id, now, continue_target=continue_target)
        original_result = context.original_result
        assert original_result is not None
        work = context.work
        first_piece = None
        if split_after is not None:
            if (
                work.range_start is None
                or work.range_end is None
                or not work.range_start <= split_after < work.range_end
            ):
                raise RemainingStudyError("残りの範囲の途中で区切ってね。")
            total_units = work.range_end - work.range_start + 1
            first_minutes = max(
                1,
                ceil(
                    work.planned_minutes
                    * (split_after - work.range_start + 1)
                    / total_units
                ),
            )
            first_piece = self._place(
                participant_id,
                context,
                replace(work, range_end=split_after, planned_minutes=first_minutes),
                context.today,
                now,
            )
            if first_piece is None:
                raise RemainingStudyError(
                    "今日に前半を入れられる枠が見つからなかったよ。"
                )
            work = replace(
                work,
                range_start=split_after + 1,
                planned_minutes=max(1, work.planned_minutes - first_minutes),
            )

        earliest = (
            context.today + timedelta(days=1)
            if destination is None or first_piece or continue_target
            else context.today
        )
        last_day = to_jst(context.end - timedelta(microseconds=1)).date()
        if destination is not None:
            if not earliest <= destination <= last_day:
                raise RemainingStudyError("現在の計画で使える日付を指定してね。")
            days = (destination,)
        else:
            days = tuple(
                earliest + timedelta(days=i)
                for i in range((last_day - earliest).days + 1)
            )

        candidates = []
        for day in days:
            proposed = self._place(
                participant_id, context, work, day, now, requested_time=requested_time
            )
            if proposed is not None:
                exceeds_target = self._exceeds_daily_target(context, proposed)
                if continue_target and (exceeds_target or any(
                    self._misses_deadline(proposed, deadline) for deadline in self._deadlines(context, proposed)
                )):
                    continue
                candidates.append((exceeds_target, day, proposed))
        if not candidates:
            raise RemainingStudyError(
                "教材の順番や締切、空いている時間を守れる予定が見つからなかったよ。別の日も指定できるよ。"
            )

        last_overload, chosen_day, last_piece = min(
            candidates, key=lambda value: value[:2]
        )
        replacements = (
            (first_piece, last_piece) if first_piece is not None else (last_piece,)
        )
        deadlines = tuple(
            sorted(
                {
                    entry
                    for task in replacements
                    for entry in self._deadlines(context, task)
                },
                key=lambda entry: (
                    entry[0],
                    entry[1] or datetime.combine(entry[0], time.max, JST),
                ),
            )
        )
        return RemainingPlanChange(
            participant_id=participant_id,
            plan=context.plan,
            next_plan=context.next_plan,
            version=context.version,
            original=context.original,
            original_result=original_result,
            items_before=context.items,
            recorded_ids=context.recorded_ids,
            today=context.today,
            destination=chosen_day,
            requested_time=requested_time,
            split_after=split_after,
            replacements=replacements,
            target=context.target,
            deadlines=deadlines,
            exceeds_daily_target=last_overload
            or (
                first_piece is not None
                and self._exceeds_daily_target(context, first_piece)
            ),
            after_goal_deadline=any(
                self._misses_deadline(task, deadline)
                for task in replacements
                for deadline in self._deadlines(context, task)
            ),
            continue_target=continue_target,
        )

    def approve(
        self,
        *,
        participant_id: str,
        change: RemainingPlanChange,
        now: datetime,
    ) -> tuple[PlanItem, ...]:
        if (
            participant_id != change.participant_id
            or to_jst(now).date() != change.today
        ):
            raise RemainingStudyError(
                "状況が変わったので、最新の予定から調整し直してね。"
            )
        with transaction(self._db_path, immediate=True) as connection:
            # Hold the write lock while re-reading the plan, settings and results and inserting the new work.
            current = self.propose(
                participant_id=participant_id,
                item_id=change.original.id,
                now=now,
                destination=change.destination,
                split_after=change.split_after,
                requested_time=change.requested_time,
                continue_target=change.continue_target,
            )
            if current != change:
                raise RemainingStudyError(
                    "計画や記録が変わったので、最新の予定から調整し直してね。"
                )
            return PlanItemLifecycleService(db_path=self._db_path).schedule_remaining(
                connection,
                participant_id=participant_id,
                source=change.original,
                remaining=change.replacements,
                now=now,
                continue_target=change.continue_target,
            )

    def propose_scheduled(
        self,
        *,
        participant_id: str,
        item_id: int,
        now: datetime,
        destination: date | None = None,
        requested_time: RequestedTime | None = None,
        minutes: int | None = None,
        search_alternatives: bool = False,
    ) -> ScheduledPlanChange:
        context = self._context(participant_id, item_id, now, scheduled=True)
        original = context.original
        detailed = original.start_at is not None
        if requested_time is not None and not detailed:
            raise RemainingStudyError("この計画は日付ごとに組まれているよ。日付を指定してね。")
        if requested_time is not None and not requested_time.at_or_after and (
            requested_time.start.minute % 5
            or requested_time.start.second
            or requested_time.start.microsecond
        ):
            raise RemainingStudyError("開始時刻は5分単位で指定してね。")
        if minutes is not None and (
            not 1 <= minutes <= 1440 or (detailed and minutes % 5)
        ):
            raise RemainingStudyError(
                "時間は5分単位で指定してね。" if detailed else "学習時間は1〜1440分で指定してね。"
            )
        source_day = study_date(original)
        first_day = destination or source_day
        end_day = to_jst(context.end - timedelta(microseconds=1)).date()
        if not max(context.today, to_jst(context.plan.effective_from).date()) <= first_day <= end_day:
            raise RemainingStudyError("この計画の期間内で、これからの日付を指定してね。")
        if minutes is not None and destination is None and requested_time is None and original.start_at:
            requested_time = RequestedTime(to_jst(original.start_at).time())
        days = (
            tuple(first_day + timedelta(days=offset) for offset in range((end_day - first_day).days + 1))
            if search_alternatives else (first_day,)
        )
        work = replace(
            original,
            # A moved remainder still represents the same recorded source.
            origin=PlanItemOrigin.USER_CREATED
            if original.origin == PlanItemOrigin.USER_CREATED
            else PlanItemOrigin.USER_MODIFIED,
            planned_minutes=minutes if minutes is not None else original.planned_minutes,
            review_minutes=original.review_minutes if minutes is None else 0,
            work_description=original.work_description if minutes is None or not original.review_minutes else None,
        )
        replacement = None
        additional_moves: tuple[tuple[PlanItem, PlanItem], ...] = ()
        for day in days:
            if search_alternatives and not detailed and day == source_day:
                continue
            replacement = self._place(
                participant_id, context, work, day, now, requested_time=requested_time,
                moving=True, avoid_original=search_alternatives,
            )
            if replacement is not None:
                break

        order_conflict = False
        if replacement is None and detailed and work.range_start is not None:
            for day in days:
                replacement, additional_moves, conflict = self._place_with_material_moves(
                    participant_id, context, work, day, now, requested_time,
                    avoid_original=search_alternatives,
                )
                order_conflict = order_conflict or conflict
                if replacement is not None:
                    break

        if replacement is not None:
            if (
                replacement.start_at == original.start_at
                and replacement.study_date == original.study_date
                and replacement.planned_minutes == original.planned_minutes
            ):
                raise RemainingStudyError("その予定はすでに、指定された日程と時間に入っているよ。")
            return ScheduledPlanChange(
                participant_id, context.version, original, replacement, context.target,
                self._exceeds_daily_target(context, replacement, exclude_original=True),
                any(
                    self._misses_deadline(task, deadline)
                    for task in (replacement, *(updated for _, updated in additional_moves))
                    for deadline in self._deadlines(context, task)
                ),
                additional_moves,
            )
        if order_conflict:
            raise RemainingStudyError(
                "希望の日程に空きはあるけれど、教材の順番を守るために必要な前後の予定を調整できなかったよ。"
                "学習できる時間、締切、変更済みの予定も考慮しているよ。別の日時を指定してね。"
            )
        if detailed and not search_alternatives:
            if requested_time is not None and not requested_time.at_or_after:
                raise RemainingStudyError(
                    self._exact_time_failure(participant_id, context, work, first_day, now, requested_time)
                )
            raise RemainingStudyError(
                "希望の日程に必要な学習時間を確保できなかったよ。学習できる時間、他の予定、締切を確認して、別の日時を指定してね。"
            )
        raise RemainingStudyError(
            "空き時間や教材の順番、締切を確認したけれど、その条件で入れられる枠が見つからなかったよ。"
        )

    def approve_scheduled(
        self, *, participant_id: str, change: ScheduledPlanChange, now: datetime
    ) -> None:
        if participant_id != change.participant_id:
            raise RemainingStudyError("この予定を確認できなかったよ。")
        item = change.replacement
        with transaction(self._db_path, immediate=True) as connection:
            current = self.propose_scheduled(
                participant_id=participant_id, item_id=change.original.id, now=now,
                destination=study_date(item),
                requested_time=RequestedTime(to_jst(item.start_at).time()) if item.start_at else None,
                minutes=item.planned_minutes if item.planned_minutes != change.original.planned_minutes else None,
            )
            if current != change:
                raise RemainingStudyError("計画や記録が変わったので、変更案を作り直してね。")
            repository = PlanItemLifecycleRepository(self._db_path)
            for previous, updated in ((change.original, item), *change.additional_moves):
                repository.replace_in_transaction(
                    connection, participant_id=participant_id, previous=previous,
                    updated=updated, now=now,
                )

    def _context(
        self, participant_id: str, item_id: int, now: datetime, *, scheduled: bool = False,
        continue_target: bool = False,
    ) -> _RemainingContext:
        status = PlanVersionStatusService(self._db_path).get_status(
            participant_id=participant_id, now=now
        )
        today = to_jst(now).date()
        plan = status.active_plan
        items = tuple(self._plans.list_items(participant_id=participant_id, plan_id=plan.id)) if plan else ()
        if scheduled and status.next_plan and not any(item.id == item_id for item in items):
            plan = status.next_plan
            items = tuple(self._plans.list_items(participant_id=participant_id, plan_id=plan.id))
        if plan is None:
            raise RemainingStudyError("有効な計画が見つからなかったよ。")
        original = next(
            (item for item in items if item.id == item_id and not item.is_cancelled),
            None,
        )
        results = self._results.list_plan_results(
            participant_id=participant_id, plan_id=plan.id
        )
        result = results.get(item_id)
        if original is None:
            raise RemainingStudyError("今の計画にその予定が見つからなかったよ。")
        if scheduled and (
            result is not None or study_date(original) < today
            or (original.start_at is not None and original.start_at <= now)
        ):
            raise RemainingStudyError(
                "開始時刻を過ぎた予定は、実績を記録すると残りを調整できるよ。"
                if result is None else "この予定には実績があるよ。途中まで・未着手の記録から残りを調整できるよ。"
            )
        if not scheduled and (result is None or study_date(original) > today):
            raise RemainingStudyError("今の計画で調整できる記録が見つからなかったよ。")
        if not scheduled and any(
            item.carried_from_plan_item_id == item_id
            and item.origin == PlanItemOrigin.USER_CREATED
            and not item.is_cancelled
            for item in items
        ):
            raise RemainingStudyError("この残りの作業はすでに計画に入っているよ。")
        target = StudyTargetRepository(self._db_path).get_by_id(
            participant_id=participant_id,
            study_target_id=original.study_target_id,
        )
        if target is None or target.archived_at is not None:
            raise RemainingStudyError("学習タスクが見つからなかったよ。")
        if original.study_cycle is not None:
            raise RemainingStudyError("繰り返す範囲の予定は、学習計画の作り直しで調整してね。")
        if continue_target:
            if (
                result is None or result.status != StudyResultStatus.COMPLETED
                or target.completed_at is not None or not target.cadence
                or target.cadence.pattern != StudyPattern.FINISH or target.ranges
                or any(item.study_target_id == target.id and not item.is_cancelled and item.id not in results
                       and study_date(item) >= today for item in items)
            ):
                raise RemainingStudyError("続きの予定を追加できる状態か、学習計画で確認してね。")
            work = replace(original, id=0, origin=PlanItemOrigin.USER_CREATED, review_minutes=0,
                           planned_minutes=original.planned_minutes - original.review_minutes,
                           carried_from_plan_item_id=None, work_description=None)
        else:
            work = remaining_work(original, target, result) if result is not None else original
        if work is None or (
            work.range_start is not None and target.next_position is not None
            and (
                work.range_start < target.next_position if scheduled
                else target.next_position != work.range_start
            )
        ):
            raise RemainingStudyError(
                "教材の進み具合が変わったので、今の記録を確認してね。"
            )

        if (
            work.range_start is not None
            and work.range_end is not None
            and not all(
                any(
                    span.start_position <= position <= span.end_position
                    for span in target.ranges
                )
                for position in range(work.range_start, work.range_end + 1)
            )
        ):
            raise RemainingStudyError(
                "教材の学習範囲が変わったので、今の設定を確認してね。"
            )

        settings = ParticipantRepository(self._db_path).get_time_settings(
            participant_id
        )
        if settings is not None and settings.mode != plan.time_mode:
            raise RemainingStudyError(
                "時間設定の方式が変わっているよ。学習計画の画面で予定を見直してね。"
            )
        goal_repo = GoalRepository(self._db_path)
        return _RemainingContext(
            plan=plan,
            next_plan=status.next_plan,
            version=status.current_version,
            original=original,
            original_result=result,
            target=target,
            work=work,
            items=items,
            recorded_ids=frozenset(results),
            today=today,
            end=min(plan.horizon_end, status.next_plan.effective_from)
            if status.next_plan and status.next_plan != plan
            else plan.horizon_end,
            goals=tuple(
                goal
                for goal in goal_repo.list_active_by_participant(participant_id)
                if goal.study_target_id == target.id
            ),
            best_effort_ids=PlanItemLifecycleRepository(
                self._db_path
            ).best_effort_goal_ids(
                participant_id=participant_id,
                plan_id=plan.id,
            ),
            time_settings=settings if settings is not None else plan,
        )

    def _place(
        self,
        participant_id: str,
        context: _RemainingContext,
        work: PlanItem,
        day: date,
        now: datetime,
        *,
        within: tuple[datetime, datetime] | None = None,
        requested_time: RequestedTime | None = None,
        moving: bool = False,
        avoid_original: bool = False,
    ) -> PlanItem | None:
        day_start = datetime.combine(day, time.min, JST)
        day_end = day_start + timedelta(days=1)
        outstanding = [item for item in context.outstanding if not moving or item.id != work.id]
        related = [
            item
            for item in outstanding
            if item.study_target_id == work.study_target_id
            and item.range_start is not None
        ]
        before, after = [], []
        if work.range_start is not None and work.range_end is not None:
            for item in related:
                assert item.range_start is not None and item.range_end is not None
                if moving and item.range_end < work.range_start:
                    before.append(item)
                elif item.range_start > work.range_end:
                    after.append(item)
                else:
                    return None

        if context.plan.time_mode == PlanningTimeMode.DETAILED:
            start, end = max(day_start, now, context.plan.effective_from), min(day_end, context.end)
            preferred = (
                datetime.combine(day, requested_time.start, JST)
                if requested_time
                else None
            )
            if preferred is not None:
                start = max(start, preferred)
            start = max((start, *(item.end_at for item in before if item.end_at is not None)))
            end = min((end, *(item.start_at for item in after if item.start_at is not None)))
            if within:
                start, end = max(start, within[0]), min(end, within[1])
            if start >= end:
                return None
            fixed_items = (
                [item for item in context.items if not item.is_cancelled and item.id != work.id]
                if moving else outstanding
            )
            slots = self._available_slots(
                participant_id, start, end,
                fixed_items + ([context.original] if avoid_original else []),
            )
            duration = ceil(work.planned_minutes / 5) * 5
            slot = next(
                (slot for slot in slots if slot.duration_minutes >= duration), None
            )
            if slot is None or (
                requested_time is not None
                and not requested_time.at_or_after
                and slot.start_at != preferred
            ):
                return None
            proposed = replace(
                work,
                start_at=slot.start_at,
                end_at=slot.start_at + timedelta(minutes=duration),
                planned_minutes=duration,
            )
        else:
            if (
                day_start < context.plan.effective_from or day_end > context.end
                or any(study_date(item) > day for item in before)
                or any(study_date(item) < day for item in after)
            ):
                return None
            following_positions = [
                item.sequence_in_day for item in after
                if item.study_date == day and item.sequence_in_day is not None
            ]
            sequence = (
                min(following_positions)
                if following_positions
                else 1
                + max(
                    (
                        item.sequence_in_day
                        for item in context.items
                        if item.study_date == day and item.sequence_in_day is not None
                    ),
                    default=-1,
                )
            )
            if moving and context.original.study_date == day:
                assert context.original.sequence_in_day is not None
                sequence = context.original.sequence_in_day
            if moving and any(
                item.study_date == day and item.sequence_in_day is not None
                and item.sequence_in_day >= sequence for item in before
            ):
                return None
            if not moving and (
                context.original.study_date == day
                and context.original.sequence_in_day is not None
                and sequence <= context.original.sequence_in_day
            ):
                return None
            proposed = replace(work, study_date=day, sequence_in_day=sequence)

        if (
            context.target.deadline_date is not None
            and day > context.target.deadline_date
        ):
            return None
        if any(
            goal.id not in context.best_effort_ids
            and self._misses_deadline(proposed, self._goal_deadline(goal))
            for goal in self._relevant_goals(context, proposed)
        ):
            return None
        return proposed

    def _available_slots(
        self,
        participant_id: str,
        start: datetime,
        end: datetime,
        fixed_items: list[PlanItem],
    ) -> list[FreeSlot]:
        if start >= end:
            return []
        availability = AvailabilityRepository(self._db_path)
        return FreeSlotBuilder().build(
            window_start=start,
            window_end=end,
            weekly_available_times=availability.list_available_times(participant_id),
            extra_available_times=availability.list_extra_available_times(participant_id),
            busy_events=availability.list_busy_events(participant_id),
            fixed_plan_items=fixed_items,
            minimum_slot_minutes=5,
        )

    def _hard_deadline_end(self, context: _RemainingContext, task: PlanItem) -> datetime:
        deadlines = [context.end]
        if context.target.deadline_date is not None:
            deadlines.append(datetime.combine(context.target.deadline_date + timedelta(days=1), time.min, JST))
        for goal in self._relevant_goals(context, task):
            if goal.id not in context.best_effort_ids:
                day, exact = self._goal_deadline(goal)
                deadlines.append(exact or datetime.combine(day + timedelta(days=1), time.min, JST))
        return min(deadlines)

    def _exact_time_failure(
        self, participant_id: str, context: _RemainingContext, work: PlanItem,
        day: date, now: datetime, requested_time: RequestedTime,
    ) -> str:
        start = datetime.combine(day, requested_time.start, JST)
        end = start + timedelta(minutes=ceil(work.planned_minutes / 5) * 5)
        day_end = datetime.combine(day + timedelta(days=1), time.min, JST)
        if start < max(now, context.plan.effective_from) or end > min(day_end, context.end):
            return "指定時刻から学習を終えるまでの時間が、これからの計画期間の中に収まらないよ。"
        if end > self._hard_deadline_end(context, work):
            return "指定時刻に始めると、教材や目標の締切までに学習を終えられないよ。"
        if any(
            item.id != work.id and not item.is_cancelled
            and item.start_at is not None and item.end_at is not None
            and item.start_at < end and start < item.end_at
            for item in context.items
        ):
            return "指定した時間帯は別の学習予定と重なっているよ。別の時刻を指定してね。"
        if any(
            event.start_at < end and start < event.end_at
            for event in AvailabilityRepository(self._db_path).list_busy_events(participant_id)
        ):
            return "指定した時間帯は学習できない予定と重なっているよ。別の時刻を指定してね。"
        return "指定時刻から必要な学習時間が、設定されている学習可能時間に収まらないよ。"

    def _place_with_material_moves(
        self,
        participant_id: str,
        context: _RemainingContext,
        work: PlanItem,
        day: date,
        now: datetime,
        requested_time: RequestedTime | None,
        *,
        avoid_original: bool,
    ) -> tuple[PlanItem | None, tuple[tuple[PlanItem, PlanItem], ...], bool]:
        """Try a free requested slot, then restore material order around it."""
        day_start = datetime.combine(day, time.min, JST)
        earliest = max(now, context.plan.effective_from)
        start = max(day_start, earliest)
        end = min(day_start + timedelta(days=1), self._hard_deadline_end(context, work))
        preferred = datetime.combine(day, requested_time.start, JST) if requested_time else None
        if preferred is not None:
            start = max(start, preferred)

        other_items = [item for item in context.items if not item.is_cancelled and item.id != work.id]
        anchor_slots = self._available_slots(
            participant_id, start, end,
            other_items + ([context.original] if avoid_original else []),
        )
        duration = timedelta(minutes=ceil(work.planned_minutes / 5) * 5)
        exact_time = preferred if requested_time and not requested_time.at_or_after else None
        anchor_slots = [
            slot for slot in anchor_slots
            if slot.end_at - slot.start_at >= duration
            and (exact_time is None or slot.start_at == exact_time)
        ]
        if not anchor_slots:
            return None, (), False

        ordered = [work] + [
            item for item in context.outstanding
            if item.id != work.id and item.study_target_id == work.study_target_id
            and item.range_start is not None
        ]
        if any(item.range_start is None or item.range_end is None for item in ordered):
            return None, (), True
        ordered.sort(key=lambda item: (item.range_start or 0, item.id))
        for previous, following in pairwise(ordered):
            assert previous.range_end is not None and following.range_start is not None
            if previous.range_end >= following.range_start:
                return None, (), True
        index = next(index for index, item in enumerate(ordered) if item.id == work.id)
        movable_ids = {
            item.id for item in ordered if item.id != work.id
            and item.origin == PlanItemOrigin.SYSTEM_GENERATED
            and item.start_at is not None and item.start_at > now
            and item.end_at == item.start_at + timedelta(minutes=item.planned_minutes)
            and item.planned_minutes % 5 == 0
            and item.range_start is not None and item.range_end is not None
            and (context.target.next_position is None or item.range_start >= context.target.next_position)
            and all(
                any(span.start_position <= position <= span.end_position for span in context.target.ranges)
                for position in range(item.range_start, item.range_end + 1)
            )
        }
        # Only related, unstarted generated tasks may be automatically adjusted.
        # Existing manual changes and all other tasks remain fixed obstacles.
        free_slots = self._available_slots(
            participant_id, earliest, context.end,
            [item for item in other_items if item.id not in movable_ids],
        )
        for slot in anchor_slots:
            begins = slot.start_at
            while begins + duration <= slot.end_at:
                anchor = replace(
                    work, start_at=begins, end_at=begins + duration,
                    planned_minutes=int(duration.total_seconds() // 60),
                )
                moves = self._restore_material_order(
                    context, anchor, ordered[:index], ordered[index + 1:], movable_ids, free_slots,
                )
                if moves is not None:
                    return anchor, moves, True
                if exact_time is not None:
                    break
                begins += timedelta(minutes=5)
        return None, (), True

    def _restore_material_order(
        self,
        context: _RemainingContext,
        anchor: PlanItem,
        before: list[PlanItem],
        after: list[PlanItem],
        movable_ids: set[int],
        free_slots: list[FreeSlot],
    ) -> tuple[tuple[PlanItem, PlanItem], ...] | None:
        assert anchor.start_at is not None and anchor.end_at is not None
        moves = []
        for backwards, tasks, boundary in (
            (True, list(reversed(before)), anchor.start_at),
            (False, after, anchor.end_at),
        ):
            for task in tasks:
                assert task.start_at is not None and task.end_at is not None
                updated = task
                if (backwards and task.end_at > boundary) or (not backwards and task.start_at < boundary):
                    if task.id not in movable_ids:
                        return None
                    deadline = self._hard_deadline_end(context, task)
                    duration = timedelta(minutes=task.planned_minutes)
                    for slot in reversed(free_slots) if backwards else free_slots:
                        start = slot.start_at if backwards else max(slot.start_at, ceil_to_5_minutes(boundary))
                        end = min(slot.end_at, floor_to_5_minutes(deadline))
                        if backwards:
                            end = min(end, floor_to_5_minutes(boundary))
                        if end - start >= duration:
                            begins = end - duration if backwards else start
                            updated = replace(task, start_at=begins, end_at=begins + duration)
                            moves.append((task, updated))
                            break
                    else:
                        return None
                next_boundary = updated.start_at if backwards else updated.end_at
                assert next_boundary is not None
                boundary = next_boundary
        return tuple(sorted(moves, key=lambda pair: pair[0].range_start or 0))

    @staticmethod
    def _relevant_goals(context: _RemainingContext, work: PlanItem) -> list[Goal]:
        return [
            goal
            for goal in context.goals
            if work.range_start is None
            or not goal.ranges
            or (work.range_end is not None and any(
                span.start_position <= work.range_end
                and work.range_start <= span.end_position
                for span in goal.ranges
            ))
        ]

    def _deadlines(
        self, context: _RemainingContext, work: PlanItem
    ) -> set[tuple[date, datetime | None]]:
        deadlines = {
            self._goal_deadline(goal) for goal in self._relevant_goals(context, work)
        }
        if context.target.deadline_date is not None:
            deadlines.add((context.target.deadline_date, None))
        return deadlines

    @staticmethod
    def _goal_deadline(goal: Goal) -> tuple[date, datetime | None]:
        deadline = to_jst(goal.deadline_at)
        if goal.deadline_is_date_only:
            return (deadline.date() - timedelta(days=1), None)
        return (deadline.date(), deadline)

    @staticmethod
    def _misses_deadline(
        item: PlanItem, deadline: tuple[date, datetime | None]
    ) -> bool:
        day, exact = deadline
        if study_date(item) != day or exact is None:
            return study_date(item) > day
        # A daily task has no completion time. Keep it before a strict time-of-day deadline.
        return item.end_at is None or item.end_at > exact

    @staticmethod
    def _exceeds_daily_target(
        context: _RemainingContext, item: PlanItem, *, exclude_original: bool = False
    ) -> bool:
        day = study_date(item)
        target_minutes = context.time_settings.target_minutes_for_date(day)
        if context.plan.time_mode != PlanningTimeMode.DAILY_TARGET or target_minutes is None:
            return False
        other_planned = sum(
            task.planned_minutes
            for task in context.outstanding
            if study_date(task) == day and (not exclude_original or task.id != context.original.id)
        )
        return other_planned + item.planned_minutes > target_minutes
