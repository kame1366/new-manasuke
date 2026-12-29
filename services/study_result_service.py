from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import EllipsisType

from db.connection import connect
from domain.enums import (
    StudyResultStatus,
    StudyTargetKind,
)
from domain.errors import (
    DomainValidationError,
)
from domain.models import (
    PlanItem,
    StudyResult,
)
from domain.plan_item_grouping import (
    group_adjacent_plan_items,
    plan_item_study_date,
    scheduled_remainder_sources,
)
from domain.theme_work import theme_requires_actual_minutes
from domain.time_rules import (
    ensure_aware,
    to_jst,
)
from planning.progress_sync import (
    MaterialProgressSyncPlanner,
)
from planning.study_result_errors import (
    MaterialUnrecordedBlockError,
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
    StudyResultCorrectionOrderError,
    StudyResultNotFoundError,
)
from planning.study_result_rules import (
    MaterialStudyResultRules,
    ThemeStudyResultRules,
    derive_study_result_state,
)
from planning.study_sessions import uses_sessions
from repositories.goal_repository import (
    GoalRepository,
)
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.plan_generation_snapshot import plan_snapshot
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import (
    StudyResultRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.plan_version_status_service import PlanVersionStatusService


class StudyResultService:
    def __init__(
        self,
        *,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(
            db_path
        )

        self._result_repository = (
            StudyResultRepository(
                self._db_path
            )
        )

        self._target_repository = (
            StudyTargetRepository(
                self._db_path
            )
        )

        self._goal_repository = (
            GoalRepository(
                self._db_path
            )
        )

        self._participant_repository = (
            ParticipantRepository(
                self._db_path
            )
        )

        self._material_rules = (
            MaterialStudyResultRules()
        )

        self._sync_planner = (
            MaterialProgressSyncPlanner()
        )

    # =====================================================
    # Create
    # =====================================================

    def record(
        self,
        *,
        participant_id: str,
        plan_item_id: int,
        status: StudyResultStatus,
        now: datetime,
        actual_end_position: (
            int | None
        ) = None,
        actual_minutes: (
            int | None
        ) = None,
        time_feeling: (
            str | None
        ) = None,
        memo: str | None = None,
        expected_plan_item: PlanItem | None = None,
    ) -> StudyResult:
        ensure_aware(
            now
        )

        report_snapshot = None
        report_version = None
        if expected_plan_item is not None:
            report_snapshot, report_version = self._theme_result_context(participant_id)
            active = PlanVersionStatusService(self._db_path).get_status(
                participant_id=participant_id, now=now
            ).active_plan
            if active is None or expected_plan_item.plan_id != active.id:
                raise DomainValidationError("The selected plan has changed")

        plan_item = (
            self._require_plan_item(
                participant_id,
                plan_item_id,
            )
        )

        if expected_plan_item is not None and plan_item != expected_plan_item:
            raise DomainValidationError("The selected plan item has changed")

        if plan_item.is_cancelled:
            raise DomainValidationError(
                "cancelled PlanItem cannot "
                "receive StudyResult"
            )

        existing = (
            self._result_repository
            .get_by_plan_item(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    plan_item_id
                ),
            )
        )

        if existing is not None:
            raise (
                StudyResultAlreadyExistsError(
                    "StudyResult already exists; "
                    "use correct()"
                )
            )

        target = (
            self._require_target(
                participant_id,
                plan_item.study_target_id,
            )
        )

        independent_material = target.kind == StudyTargetKind.MATERIAL and plan_item.study_cycle is None and (
            bool(target.independently_completed)
            or (expected_plan_item is not None and plan_item.range_start != target.next_position
                and status != StudyResultStatus.NOT_DONE)
        )
        if plan_item.study_cycle is not None or independent_material:
            if target.archived_at is not None or plan_item_study_date(plan_item) > to_jst(now).date():
                raise DomainValidationError("This session cannot be recorded")
            if status == StudyResultStatus.COMPLETED and actual_end_position not in (None, plan_item.range_end):
                raise DomainValidationError("Confirm the completed range within the selected schedule")
            evaluation = self._material_rules.evaluate(
                target=target, plan_item=plan_item, status=status,
                actual_end_position=actual_end_position, correction=True,
            )
            snapshot, version = ((report_snapshot, report_version) if report_snapshot is not None
                                 else self._theme_result_context(participant_id))
            return self._result_repository.insert_theme_result(
                participant_id=participant_id, plan_item=plan_item, status=status,
                actual_end_position=evaluation.normalized_actual_end_position,
                actual_minutes=None, time_feeling=None, memo=None, now=now,
                expected_snapshot=snapshot, expected_planning_data_version=version,
                independent_material=independent_material,
            )

        if (
            target.kind
            == StudyTargetKind.MATERIAL
        ):
            if (
                actual_minutes is not None
                or time_feeling is not None
                or memo is not None
            ):
                raise DomainValidationError(
                    "Material StudyResult does "
                    "not use actual_minutes, "
                    "time_feeling or memo"
                )

            evaluation = (
                self._material_rules
                .evaluate(
                    target=target,
                    plan_item=plan_item,
                    status=status,
                    actual_end_position=(
                        actual_end_position
                    ),
                    correction=False,
                )
            )

            current_version = (
                report_version if report_version is not None else self._require_version(participant_id)
            )

            candidates = (
                self
                ._result_repository
                .load_progress_sync_candidates(
                    participant_id=(
                        participant_id
                    ),
                    study_target_id=(
                        target.id
                    ),
                    now=now,
                    source_planning_data_version=(
                        current_version
                    ),
                    exclude_plan_item_id=plan_item.id,
                )
            )

            decisions = (
                self._sync_planner.build(
                    target=target,
                    new_next_position=(
                        evaluation
                        .new_next_position
                    ),
                    candidates=candidates,
                )
            )

            assert (
                target.next_position
                is not None
            )

            return (
                self._result_repository
                .insert_material_result_atomic(
                    participant_id=(
                        participant_id
                    ),
                    plan_item=(
                        plan_item
                    ),
                    status=status,
                    actual_end_position=(
                        evaluation
                        .normalized_actual_end_position
                    ),
                    new_next_position=(
                        evaluation
                        .new_next_position
                    ),
                    expected_old_next_position=(
                        target.next_position
                    ),
                    expected_planning_data_version=(
                        current_version
                    ),
                    sync_decisions=(
                        decisions
                    ),
                    now=now,
                    expected_snapshot=report_snapshot,
                )
            )

        if (
            target.kind
            == StudyTargetKind.THEME
        ):
            if actual_end_position is not None:
                raise DomainValidationError(
                    "Theme does not use "
                    "actual_end_position"
                )

            snapshot, version = (
                (report_snapshot, report_version) if report_snapshot is not None
                else self._theme_result_context(participant_id)
            )
            requires_actual_minutes = (
                self
                .theme_requires_actual_minutes(
                    participant_id=(
                        participant_id
                    ),
                    study_target_id=(
                        target.id
                    ),
                )
            )

            ThemeStudyResultRules.validate(
                target=target,
                plan_item=plan_item,
                status=status,
                actual_end_position=None,
                actual_minutes=(
                    actual_minutes
                ),
                requires_actual_minutes=(
                    requires_actual_minutes
                ),
            )

            return (
                self._result_repository
                .insert_theme_result(
                    participant_id=(
                        participant_id
                    ),
                    plan_item=(
                        plan_item
                    ),
                    status=status,
                    actual_minutes=(
                        actual_minutes
                    ),
                    time_feeling=(
                        time_feeling
                    ),
                    memo=memo,
                    now=now, expected_snapshot=snapshot, expected_planning_data_version=version,
                )
            )

        raise DomainValidationError(
            "unsupported StudyTarget kind"
        )

    def record_replan_completions(
        self, *, participant_id: str, selected: tuple[PlanItem, ...], now: datetime,
        expected_state: tuple[int, int],
    ) -> None:
        """Save the explicitly selected completions together, including gaps in material progress."""
        snapshot, version = self._theme_result_context(participant_id)
        status = PlanVersionStatusService(self._db_path).get_status(participant_id=participant_id, now=now)
        if (version, status.latest_saved_id) != expected_state:
            raise DomainValidationError("The selected plan has changed")
        candidates = set(item.id for item in self._result_repository.find_material_unrecorded_started(
            participant_id=participant_id, now=now, include_configured_themes=True,
        ))
        results = []
        independent = set()
        for item in selected:
            if (item.id not in candidates or item != self._require_plan_item(participant_id, item.id)):
                raise DomainValidationError("A selected schedule is no longer available")
            candidates.remove(item.id)
            target = self._require_target(participant_id, item.study_target_id)
            end = None
            if target.kind == StudyTargetKind.MATERIAL:
                end = self._material_rules.evaluate(
                    target=target, plan_item=item, status=StudyResultStatus.COMPLETED,
                    actual_end_position=None, correction=True,
                ).normalized_actual_end_position
                if item.study_cycle is None:
                    independent.add(item.id)
            elif self.theme_requires_actual_minutes(participant_id=participant_id, study_target_id=target.id):
                raise DomainValidationError("Actual minutes must be recorded for this study goal")
            results.append(StudyResult(0, participant_id, item.id, item.study_target_id,
                                       StudyResultStatus.COMPLETED, actual_end_position=end))
        if results:
            self._result_repository.insert_group_results_atomic(
                participant_id=participant_id, results=tuple(results), expected_snapshot=snapshot,
                expected_planning_data_version=version, now=now, record_day=to_jst(now).date(),
                independent_item_ids=frozenset(independent),
            )

    def record_group(
        self,
        *,
        participant_id: str,
        group: tuple[PlanItem, ...],
        unrecorded_ids: tuple[int, ...],
        status: StudyResultStatus,
        now: datetime,
        last_item_id: int | None = None,
        actual_end_position: int | None = None,
        last_item_completed: bool = False,
        actual_minutes: int | None = None,
    ) -> tuple[StudyResult, ...]:
        """Record an adjacent card, preserving already recorded member results."""
        ensure_aware(now)
        if status not in (StudyResultStatus.COMPLETED, StudyResultStatus.PARTIAL, StudyResultStatus.NOT_DONE):
            raise DomainValidationError("Unsupported grouped result status")
        connection = connect(self._db_path)
        try:
            snapshot = plan_snapshot(connection, participant_id)
        finally:
            connection.close()
        version = self._require_version(participant_id)
        active = PlanVersionStatusService(self._db_path).get_status(
            participant_id=participant_id, now=now,
        ).active_plan
        if len(group) < 2 or active is None or group[0].plan_id != active.id:
            raise DomainValidationError("Select a group in the active plan")
        plan_items = PlanRepository(self._db_path).list_items(
            participant_id=participant_id, plan_id=active.id,
        )
        moved = scheduled_remainder_sources(plan_items)
        groups = group_adjacent_plan_items([item for item in plan_items if item.id not in moved])
        if group not in groups or any(item.is_cancelled for item in group):
            raise DomainValidationError("The selected group has changed")
        target = self._require_target(participant_id, group[0].study_target_id)
        if target.archived_at is not None:
            raise DomainValidationError("Archived tasks cannot receive group results")
        existing = self._result_repository.list_plan_results(
            participant_id=participant_id, plan_id=active.id,
        )
        items = tuple(item for item in group if item.id not in existing)
        if not items or tuple(item.id for item in items) != unrecorded_ids:
            raise StudyResultAlreadyExistsError("The group's recorded state has changed")

        # Partial completion identifies the precise last worked-on member.
        if status == StudyResultStatus.PARTIAL:
            if last_item_id not in unrecorded_ids:
                raise DomainValidationError("Select the last worked-on item")
            stop_index = unrecorded_ids.index(last_item_id)
        else:
            stop_index = len(items) - 1 if status == StudyResultStatus.COMPLETED else -1

        if target.kind == StudyTargetKind.MATERIAL:
            if actual_minutes is not None:
                raise DomainValidationError("Material results do not use actual minutes")
            if status != StudyResultStatus.PARTIAL and actual_end_position is not None:
                raise DomainValidationError("Only partial groups use an actual end position")
            last_item_completed = (
                status == StudyResultStatus.PARTIAL
                and actual_end_position == items[stop_index].range_end
            )
        elif actual_end_position is not None:
            raise DomainValidationError("Theme results do not use a material position")

        statuses = [
            StudyResultStatus.COMPLETED if index < stop_index or (
                index == stop_index and (status == StudyResultStatus.COMPLETED or last_item_completed)
            ) else StudyResultStatus.PARTIAL if index == stop_index else StudyResultStatus.NOT_DONE
            for index in range(len(items))
        ]
        if status == StudyResultStatus.PARTIAL and all(s == StudyResultStatus.COMPLETED for s in statuses):
            raise DomainValidationError("Use completed when every member is finished")

        results = []
        next_position = None
        decisions = ()
        independent = set()
        if target.kind == StudyTargetKind.MATERIAL and target.independently_completed:
            for item, member_status in zip(items, statuses):
                if member_status == StudyResultStatus.NOT_DONE and status == StudyResultStatus.PARTIAL:
                    break
                position = actual_end_position if member_status == StudyResultStatus.PARTIAL else None
                evaluation = self._material_rules.evaluate(
                    target=target, plan_item=item, status=member_status, actual_end_position=position, correction=True,
                )
                independent.add(item.id)
                results.append(StudyResult(0, participant_id, item.id, target.id, member_status,
                                           actual_end_position=evaluation.normalized_actual_end_position))
        elif target.kind == StudyTargetKind.MATERIAL:
            next_position = target.next_position
            for item, member_status in zip(items, statuses):
                if member_status == StudyResultStatus.NOT_DONE and status == StudyResultStatus.PARTIAL:
                    break
                position = actual_end_position if member_status == StudyResultStatus.PARTIAL else None
                evaluation = self._material_rules.evaluate(
                    target=replace(target, next_position=next_position), plan_item=item,
                    status=member_status, actual_end_position=position,
                )
                next_position = evaluation.new_next_position
                results.append(StudyResult(
                    0, participant_id, item.id, target.id, member_status,
                    actual_end_position=evaluation.normalized_actual_end_position,
                ))
            candidates = self._result_repository.load_progress_sync_candidates(
                participant_id=participant_id, study_target_id=target.id,
                now=now, source_planning_data_version=version,
            )
            # The batch members themselves are being recorded, so they cannot
            # become progress-sync targets, even when their times are in the future.
            candidates = tuple(replace(
                candidate, future_plan_items=tuple(
                    item for item in candidate.future_plan_items if item.id not in unrecorded_ids
                ),
            ) for candidate in candidates)
            decisions = self._sync_planner.build(
                target=target, new_next_position=next_position, candidates=candidates,
            )
        else:
            required = self.theme_requires_actual_minutes(
                participant_id=participant_id, study_target_id=target.id,
            )
            if actual_minutes is not None and actual_minutes < 0:
                raise DomainValidationError("Actual minutes must be non-negative")
            if status == StudyResultStatus.NOT_DONE:
                if actual_minutes not in (None, 0):
                    raise DomainValidationError("Untouched work has zero actual minutes")
                actual_minutes = 0 if required or actual_minutes is not None else None
            # Allocate a user-supplied total proportionally across worked-on
            # slots. Cumulative integer division preserves the exact total.
            weights = [item.planned_minutes if member_status != StudyResultStatus.NOT_DONE else 0
                       for item, member_status in zip(items, statuses)]
            total_weight = sum(weights)
            cumulative = assigned = 0
            for item, member_status, weight in zip(items, statuses, weights):
                if member_status == StudyResultStatus.NOT_DONE and status == StudyResultStatus.PARTIAL:
                    break
                cumulative += weight
                minutes = None
                if actual_minutes is not None:
                    through = actual_minutes * cumulative // total_weight if total_weight else 0
                    minutes = through - assigned
                    assigned = through
                ThemeStudyResultRules.validate(
                    target=target, plan_item=item, status=member_status,
                    actual_end_position=None, actual_minutes=minutes,
                    requires_actual_minutes=required,
                )
                results.append(StudyResult(
                    0, participant_id, item.id, target.id, member_status, actual_minutes=minutes,
                ))

        return self._result_repository.insert_group_results_atomic(
            participant_id=participant_id, results=tuple(results), expected_snapshot=snapshot,
            expected_planning_data_version=version, now=now,
            record_day=plan_item_study_date(items[0]),
            new_next_position=next_position, sync_decisions=decisions,
            independent_item_ids=frozenset(independent),
        )

    # =====================================================
    # Correct
    # =====================================================

    def correct(
        self,
        *,
        participant_id: str,
        plan_item_id: int,
        status: StudyResultStatus,
        now: datetime,
        actual_end_position: (
            int | None
        ) = None,
        actual_minutes: int | None | EllipsisType = ...,
        time_feeling: (
            str | None
        ) = None,
        memo: str | None = None,
        retract: bool = False,
    ) -> StudyResult:
        ensure_aware(
            now
        )
        if retract and status != StudyResultStatus.NOT_DONE:
            raise DomainValidationError("Withdrawal requires clearing the result")

        plan_item = (
            self._require_plan_item(
                participant_id,
                plan_item_id,
            )
        )

        previous = (
            self._result_repository
            .get_by_plan_item(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    plan_item_id
                ),
            )
        )

        if previous is None:
            raise StudyResultNotFoundError(
                "StudyResult not found"
            )

        target = (
            self._require_target(
                participant_id,
                previous.study_target_id,
            )
        )

        # Preserve a previously recorded time when a caller edits only other
        # fields. An explicit None is still an intentional clearing request.
        if actual_minutes is ...:
            actual_minutes = previous.actual_minutes
        if retract:
            actual_minutes = None
            actual_end_position = None

        independent_material = target.kind == StudyTargetKind.MATERIAL and self._result_repository.is_independent_material(previous)
        if plan_item.study_cycle is not None or independent_material:
            evaluation = self._material_rules.evaluate(
                target=target, plan_item=plan_item, status=status,
                actual_end_position=actual_end_position, correction=True,
            )
            snapshot, version = self._theme_result_context(participant_id)
            return self._result_repository.correct_theme_result(
                participant_id=participant_id, previous=previous, status=status,
                actual_end_position=evaluation.normalized_actual_end_position,
                actual_minutes=None, time_feeling=None, memo=None, now=now,
                expected_snapshot=snapshot, expected_planning_data_version=version,
                retract=retract,
                independent_material=independent_material,
            )

        # Group recording can add later untouched material entries without
        # advancing progress. They must not block correction of the actual
        # progress frontier, while later completed/partial work still locks it.
        if not uses_sessions(target) and self._result_repository.has_later_result(
            participant_id=participant_id, study_target_id=target.id,
            plan_item_id=plan_item_id, ignore_not_done=target.kind == StudyTargetKind.MATERIAL,
        ):
            raise StudyResultCorrectionLockedError("a later StudyResult exists for this StudyTarget")

        if (
            target.kind
            == StudyTargetKind.MATERIAL
        ):
            if (
                actual_minutes is not None
                or time_feeling is not None
                or memo is not None
            ):
                raise DomainValidationError(
                    "Material StudyResult does "
                    "not use Theme fields"
                )

            has_later_untouched = self._result_repository.has_later_result(
                participant_id=participant_id, study_target_id=target.id, plan_item_id=plan_item_id,
            )
            if previous.status == StudyResultStatus.NOT_DONE or has_later_untouched:
                previous_progress = self._material_rules.evaluate(
                    target=target, plan_item=plan_item, status=previous.status,
                    actual_end_position=previous.actual_end_position, correction=True,
                )
                if target.next_position != previous_progress.new_next_position:
                    raise StudyResultCorrectionOrderError(
                        "a material result can only be corrected at the current progress frontier"
                    )

            evaluation = (
                self._material_rules
                .evaluate(
                    target=target,
                    plan_item=plan_item,
                    status=status,
                    actual_end_position=(
                        actual_end_position
                    ),
                    correction=True,
                )
            )

            current_version = (
                self._require_version(
                    participant_id
                )
            )

            candidates = (
                self
                ._result_repository
                .load_progress_sync_candidates(
                    participant_id=(
                        participant_id
                    ),
                    study_target_id=(
                        target.id
                    ),
                    now=now,
                    source_planning_data_version=(
                        current_version
                    ),
                )
            )

            decisions = (
                self._sync_planner.build(
                    target=target,
                    new_next_position=(
                        evaluation
                        .new_next_position
                    ),
                    candidates=candidates,
                )
            )

            assert (
                target.next_position
                is not None
            )

            return (
                self._result_repository
                .correct_material_result_atomic(
                    participant_id=(
                        participant_id
                    ),
                    plan_item=(
                        plan_item
                    ),
                    previous=previous,
                    status=status,
                    actual_end_position=(
                        evaluation
                        .normalized_actual_end_position
                    ),
                    new_next_position=(
                        evaluation
                        .new_next_position
                    ),
                    expected_old_next_position=(
                        target.next_position
                    ),
                    expected_planning_data_version=(
                        current_version
                    ),
                    sync_decisions=(
                        decisions
                    ),
                    now=now,
                    retract=retract,
                )
            )

        if (
            target.kind
            == StudyTargetKind.THEME
        ):
            snapshot, version = self._theme_result_context(participant_id)
            requires_actual_minutes = (
                self
                .theme_requires_actual_minutes(
                    participant_id=(
                        participant_id
                    ),
                    study_target_id=(
                        target.id
                    ),
                    previous_minutes=previous.actual_minutes,
                )
            )

            if not retract:
                ThemeStudyResultRules.validate(
                    target=target, plan_item=plan_item, status=status,
                    actual_end_position=actual_end_position, actual_minutes=actual_minutes,
                    requires_actual_minutes=requires_actual_minutes,
                )

            return (
                self._result_repository
                .correct_theme_result(
                    participant_id=(
                        participant_id
                    ),
                    previous=previous,
                    status=status,
                    actual_minutes=(
                        actual_minutes
                    ),
                    time_feeling=(
                        time_feeling
                    ),
                    memo=memo,
                    now=now, expected_snapshot=snapshot, expected_planning_data_version=version,
                    retract=retract,
                )
            )

        raise DomainValidationError(
            "unsupported StudyTarget kind"
        )

    # =====================================================
    # Query / UNRECORDED
    # =====================================================

    def get_state(
        self,
        *,
        participant_id: str,
        plan_item_id: int,
    ) -> str:
        plan_item = (
            self._require_plan_item(
                participant_id,
                plan_item_id,
            )
        )

        result = (
            self._result_repository
            .get_by_plan_item(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    plan_item_id
                ),
            )
        )

        return derive_study_result_state(
            plan_item=plan_item,
            result=result,
        )

    def assert_replan_ready(
        self,
        *,
        participant_id: str,
        now: datetime,
    ) -> None:
        """
        replan前に呼ぶ。

        start済みMaterial PlanItemに
        UNRECORDEDが残っていれば、
        concrete rangeを安全に決められない。
        """
        ensure_aware(
            now
        )

        blocking_items = (
            self._result_repository
            .find_material_unrecorded_started(
                participant_id=(
                    participant_id
                ),
                now=now,
            )
        )

        if blocking_items:
            ids = [
                item.id
                for item in blocking_items
            ]

            raise (
                MaterialUnrecordedBlockError(
                    "Material StudyResult is "
                    "required before replan; "
                    f"plan_item_ids={ids}"
                )
            )

    # =====================================================
    # Helpers
    # =====================================================

    def _require_plan_item(
        self,
        participant_id: str,
        plan_item_id: int,
    ):
        plan_item = (
            self._result_repository
            .get_plan_item(
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    plan_item_id
                ),
            )
        )

        if plan_item is None:
            raise DomainValidationError(
                "PlanItem not found"
            )

        return plan_item

    def _require_target(
        self,
        participant_id: str,
        study_target_id: int,
    ):
        target = (
            self._target_repository
            .get_by_id(
                participant_id,
                study_target_id,
            )
        )

        if target is None:
            raise DomainValidationError(
                "StudyTarget not found"
            )

        return target

    def _require_version(
        self,
        participant_id: str,
    ) -> int:
        version = (
            self._participant_repository
            .get_planning_data_version(
                participant_id
            )
        )

        if version is None:
            raise DomainValidationError(
                "participant not found"
            )

        return version

    def _theme_result_context(self, participant_id: str) -> tuple[str, int]:
        connection = connect(self._db_path)
        try:
            return plan_snapshot(connection, participant_id), self._require_version(participant_id)
        finally:
            connection.close()

    def theme_requires_actual_minutes(
        self, *, participant_id: str, study_target_id: int, previous_minutes: int | None = None,
    ) -> bool:
        target = self._require_target(participant_id, study_target_id)
        if target.kind != StudyTargetKind.THEME:
            return False
        goals = self._goal_repository.list_active_by_participant(participant_id)
        completed = self._result_repository.sum_theme_actual_minutes_by_target(participant_id=participant_id)
        return theme_requires_actual_minutes(
            target, goals, completed.get(study_target_id, 0), previous_minutes=previous_minutes,
        )
