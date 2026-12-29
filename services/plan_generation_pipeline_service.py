# services/plan_generation_pipeline_service.py

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from openai import OpenAI

from ai.day_planning_models import DayPlanningOutput
from ai.errors import (
    AIConfigurationError,
    AIGenerationError,
    AIOutputInvalidError,
    AIPlacementInvalidError,
    AIRequestTimeoutError,
    AIStudyWorkloadError,
    PlanningDataChangedError,
)
from ai.planning_generator import DAY_PLANNING_PROMPT_VERSION, PlanningGenerator
from ai.planning_models import (
    PlanningAllocation,
    PlanningOutput,
)
from ai.planning_output_validator import (
    PlanningOutputValidator,
)
from config import ConfigurationError, get_settings
from db.connection import connect, transaction
from domain.enums import (
    AttemptStage,
    AttemptStatus,
    GoalMode,
    GoalType,
    Importance,
    PlanItemOrigin,
    PlanningTimeMode,
    PlanOperationType,
    StudyResultStatus,
    StudyTargetKind,
)
from domain.errors import DomainValidationError
from domain.models import (
    AvailableTime,
    BusyEvent,
    ExtraAvailableTime,
    Goal,
    GoalRange,
    LearningPolicy,
    Plan,
    PlanGenerationAttempt,
    PlanItem,
    StudyTarget,
)
from domain.plan_item_grouping import scheduled_remainder_sources
from domain.study_cadence import StudyPattern
from domain.theme_work import theme_remaining_minutes
from domain.time_rules import (
    JST,
    daily_target_for_date,
    ensure_aware,
    from_db_utc,
    to_db_utc,
    to_jst,
)
from planning.ai_day_allocation import (
    Candidate,
    allocate_daily,
    build_payload,
    daily_candidates,
    daily_deadline_loads,
    daily_indivisible_excess,
    daily_workload_witness,
    detailed_candidates,
    detailed_workload_witness,
    place_detailed,
    validate_detailed_workload,
    validate_target_coverage,
)
from planning.attempt_errors import (
    AttemptNotActiveError,
    AttemptStageError,
    DeadlineSelectionInfeasibleError,
    PlanValidationFailedError,
)
from planning.feasibility_analyzer import (
    DeadlineFeasibilityAnalyzer,
    FeasibilityResult,
)
from planning.free_slot_builder import (
    FreeSlot,
    FreeSlotBuilder,
)
from planning.greedy_scheduler import (
    GreedyScheduler,
    ScheduleResult,
)
from planning.optional_allocation import (
    OptionalAllocationContextBuilder,
)
from planning.optional_work_chunk_builder import (
    OptionalWorkChunkBuilder,
)
from planning.replan_rules import (
    CarryForwardPlanItem,
    ReplanRules,
    UserModifiedConflictError,
)
from planning.study_breaks import (
    MAX_CONTINUOUS_STUDY_MINUTES,
    fixed_study_intervals,
    maximum_study_minutes,
    placement_interval,
    recovery_witness_slots,
    valid_study_timeline,
)
from planning.study_sessions import cycle_ranges, session_windows, uses_sessions
from planning.study_workload import WorkloadRequirement, default_study_minutes
from planning.target_coverage import (
    required_target_ids as registered_required_target_ids,
)
from planning.target_coverage import (
    validate_covered_target_ids,
)
from planning.weekly_progress import (
    calculate_weekly_progress,
    limit_weekly_candidates,
)
from planning.work_chunk_builder import (
    WorkChunk,
    WorkChunkBuilder,
    scheduled_duration_minutes,
)
from planning.work_segment_builder import (
    WorkSegment,
    WorkSegmentBuilder,
)
from repositories.ai_interaction_repository import (
    AIInteractionRepository,
)
from repositories.availability_repository import (
    AvailabilityRepository,
)
from repositories.goal_repository import GoalRepository
from repositories.learning_policy_repository import (
    LearningPolicyRepository,
)
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.plan_generation_attempt_repository import (
    PlanGenerationAttemptRepository,
)
from repositories.plan_generation_checkpoint_repository import (
    PlanGenerationCheckpointRepository,
)
from repositories.plan_generation_snapshot import assert_plan_snapshot, plan_snapshot
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import (
    StudyResultRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from services.plan_generation_attempt_service import (
    PlanGenerationAttemptService,
)
from services.planning_ai_service import (
    PlanningAIService,
)
from services.reflection_memory import ReflectionMemory

ERROR_SCHEDULING_FAILED = (
    "SCHEDULING_FAILED"
)

ERROR_SOURCE_DATA_INCOMPLETE = (
    "SOURCE_DATA_INCOMPLETE"
)

ERROR_USER_MODIFIED_CONFLICT = (
    "USER_MODIFIED_CONFLICT"
)

ERROR_AI_FAILED = (
    "AI_FAILED"
)

ERROR_AI_OUTPUT_INVALID = (
    "AI_OUTPUT_INVALID"
)

ERROR_SCHEDULING_RETRY = (
    "SCHEDULING_RETRY"
)


class SchedulingFailedError(
    RuntimeError
):
    pass


class SourceDataIncompleteError(
    RuntimeError
):
    pass


@dataclass(frozen=True, slots=True)
class PlanPreflight:
    messages: tuple[str, ...] = ()
    blocked: bool = False
    unrecorded_material: tuple[PlanItem, ...] = ()


@dataclass(
    frozen=True,
    slots=True,
)
class PlanGenerationPipelineResult:
    """
    generate() の結果。

    全STRICTが不可能な場合はPlanを生成せず、
    AWAITING_GOAL_DECISIONを返す。
    """

    attempt_id: int
    stage: AttemptStage

    plan: Plan | None = None

    feasibility: (
        FeasibilityResult | None
    ) = None
    preflight_messages: tuple[str, ...] = ()

    @property
    def awaiting_goal_decision(
        self,
    ) -> bool:
        return (
            self.stage
            == AttemptStage
            .AWAITING_GOAL_DECISION
        )

    @property
    def succeeded(
        self,
    ) -> bool:
        return self.plan is not None


@dataclass(
    frozen=True,
    slots=True,
)
class _SourceData:
    study_targets: tuple[
        StudyTarget,
        ...,
    ]

    time_mode: PlanningTimeMode | None

    daily_target_minutes: int | None
    weekend_target_minutes: int | None

    goals: tuple[
        Goal,
        ...,
    ]

    learning_policies: tuple[
        LearningPolicy,
        ...,
    ]

    weekly_available_times: tuple[
        AvailableTime,
        ...,
    ]

    busy_events: tuple[
        BusyEvent,
        ...,
    ]

    extra_available_times: tuple[
        ExtraAvailableTime,
        ...,
    ]

    theme_completed_minutes_by_target: Mapping[
        int,
        int,
    ]

    def reference_minutes(self, day: date) -> int:
        if self.time_mode != PlanningTimeMode.DAILY_TARGET:
            return default_study_minutes(day)
        target = daily_target_for_date(day, self.daily_target_minutes, self.weekend_target_minutes)
        if target is None or target <= 0 or target % 5:
            raise SourceDataIncompleteError("Invalid daily target")
        return target


@dataclass(
    frozen=True,
    slots=True,
)
class _PreparedContext:
    source: _SourceData
    snapshot: str
    reference_time: datetime

    effective_from: datetime
    horizon_end: datetime

    carried_items: tuple[
        CarryForwardPlanItem,
        ...,
    ]

    fixed_plan_items: tuple[
        PlanItem,
        ...,
    ]

    free_slots: tuple[
        FreeSlot,
        ...,
    ]

    work_segments: tuple[
        WorkSegment,
        ...,
    ]
    studied_today_minutes: int = 0
    session_days: Mapping[int, set[date]] | None = None
    cycle_progress: Mapping[int, dict[int, list[tuple[int, int]]]] | None = None
    elapsed_first_day: bool = False


class PlanGenerationPipelineService:
    """
    Manasuke Plan生成pipelineのApplication Service。

    UIから呼び出すPlan生成処理は、
    原則このServiceへ集約する。

    Pipeline:

    1. Attempt start
    2. Source Data load
    3. carry-forward USER_MODIFIED
    4. FreeSlot
    5. WorkSegment
    6. baseline feasibility
    7. STRICT/BEST_EFFORT decision
    8. mandatory WorkChunk preflight
    9. optional work candidates
    10. AI allocation by day, amount and order
    11. placement on the selected days
    12. PlanValidator and atomic final save

    Daily modes use registered work candidates and daily domain validation
    without a projected calendar feasibility snapshot.
    """

    def __init__(
        self,
        *,
        db_path: str | Path,
        stale_after: timedelta = timedelta(
            minutes=30
        ),
        planning_generator: (
            PlanningGenerator | None
        ) = None,
        planning_ai_service: (
            PlanningAIService | None
        ) = None,
        planning_output_validator: (
            PlanningOutputValidator | None
        ) = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            stale_after.total_seconds()
            <= 0
        ):
            raise ValueError(
                "stale_after must be positive"
            )

        self._db_path = Path(
            db_path
        )
        self._clock = clock

        self._stale_after = (
            stale_after
        )

        # ==========================================
        # Repositories
        # ==========================================

        self._study_target_repository = (
            StudyTargetRepository(
                self._db_path
            )
        )

        self._goal_repository = (
            GoalRepository(
                self._db_path
            )
        )

        self._learning_policy_repository = (
            LearningPolicyRepository(
                self._db_path
            )
        )

        self._availability_repository = (
            AvailabilityRepository(
                self._db_path
            )
        )

        self._plan_repository = (
            PlanRepository(
                self._db_path
            )
        )

        self._study_result_repository = (
            StudyResultRepository(
                self._db_path
            )
        )

        self._attempt_repository = (
            PlanGenerationAttemptRepository(
                self._db_path
            )
        )

        self._checkpoint_repository = (
            PlanGenerationCheckpointRepository(
                self._db_path
            )
        )

        self._ai_interaction_repository = (
            AIInteractionRepository(
                self._db_path
            )
        )

        # ==========================================
        # Services
        # ==========================================

        self._attempt_service = (
            PlanGenerationAttemptService(
                db_path=self._db_path
            )
        )

        # ==========================================
        # Pure planning components
        # ==========================================

        self._replan_rules = (
            ReplanRules()
        )

        self._free_slot_builder = (
            FreeSlotBuilder()
        )

        self._work_segment_builder = (
            WorkSegmentBuilder()
        )

        self._feasibility_analyzer = (
            DeadlineFeasibilityAnalyzer(
                free_slot_builder=(
                    self
                    ._free_slot_builder
                )
            )
        )

        self._work_chunk_builder = (
            WorkChunkBuilder()
        )

        self._scheduler = (
            GreedyScheduler()
        )

        self._optional_context_builder = (
            OptionalAllocationContextBuilder()
        )

        self._optional_work_chunk_builder = (
            OptionalWorkChunkBuilder()
        )

        # ==========================================
        # AI②
        # ==========================================

        self._planning_generator = planning_generator

    def _day_generator(self) -> PlanningGenerator:
        if self._planning_generator is None:
            try:
                settings = get_settings()
                client = OpenAI(
                    api_key=settings.openai_api_key,
                    max_retries=0,
                    timeout=settings.openai_timeout_seconds,
                )
                self._planning_generator = PlanningGenerator(
                    client=client, model_name=settings.openai_model
                )
            except ConfigurationError:
                raise AIConfigurationError(
                    "Planning API configuration is invalid"
                ) from None
        return self._planning_generator

    def _generate_day_output(
        self, *, participant_id, attempt_id, prepared, candidates, validator, now,
        required_target_ids, workload=None, progress=None,
        reference_rows=(),
    ):
        mode = prepared.source.time_mode
        days = tuple(
            to_jst(prepared.effective_from).date() + timedelta(days=i) for i in range(7)
        )
        session_days = days[1:] if prepared.elapsed_first_day else days
        # The coverage set used for validation must describe the actual
        # planned placements, including only in-horizon fixed items.
        fixed_ids = {
            item.study_target_id for item in prepared.fixed_plan_items
            if not item.is_cancelled and item.planned_minutes > 0
            and item.start_at is not None and item.end_at is not None
            and prepared.effective_from <= item.start_at < item.end_at <= prepared.horizon_end
        } if mode == PlanningTimeMode.DETAILED else set()

        def validate_allocations(output):
            validate_target_coverage(output, required_target_ids, fixed_ids)
            for target in prepared.source.study_targets:
                ranged = [c for c in candidates if c.target_id == target.id and c.study_cycle is not None]
                if not ranged:
                    continue
                planned_days = {row.day for row in output.allocations if row.study_target_id == target.id}
                worked = (prepared.session_days or {}).get(target.id, set())
                for window in session_windows(target, session_days, worked, set(ranged[0].eligible_days)):
                    if window.required and len(planned_days.intersection(window.days)) != window.count:
                        raise AIOutputInvalidError(
                            f"Target {target.id}: put work on exactly {window.count} dates from "
                            f"{[day.isoformat() for day in window.days]}."
                        )
            result = validator(output, days)
            if mode == PlanningTimeMode.DETAILED:
                placed_ids = {p.chunk.study_target_id for p in result
                              if prepared.effective_from <= p.start_at < p.end_at <= prepared.horizon_end
                              and p.chunk.scheduled_duration_minutes > 0}
            else:
                placed_ids = {task.study_target_id for task in result
                              if task.study_date in days and task.planned_minutes > 0}
            validate_covered_target_ids(required_target_ids, placed_ids | fixed_ids)
            return result

        # A reference allocation is offered only after the same hard checks
        # used for an AI response have accepted it.
        reference = DayPlanningOutput(allocations=list(reference_rows)) if reference_rows else None
        minimum_progress = {}
        if reference is not None:
            try:
                validate_allocations(reference)
            except AIOutputInvalidError:
                reference = None
            else:
                for row in reference.allocations:
                    if row.study_target_id in (progress or {}):
                        minimum_progress[row.study_target_id] = minimum_progress.get(row.study_target_id, 0) + row.amount

        memory_repository = ReflectionMemory(self._db_path, participant_id)
        method_targets = {candidate.target_id for candidate in candidates}

        def load_methods():
            try:
                memory = memory_repository.related(to_jst(now).date(), method_targets)
                return {item.key: item for item in memory.insights}
            except sqlite3.Error:
                return {}

        methods = {}

        def attach_methods(output, result, checkpoint_methods=None):
            by_task = {}
            for row in output.allocations:
                key = row.reflection_method_id
                if key is None:
                    continue
                method = methods.get(key)
                if checkpoint_methods is not None and (
                    method is None or checkpoint_methods.get(str(key)) != method.version
                ):
                    continue
                if method is None or method.target_id != row.study_target_id:
                    raise AIOutputInvalidError("Reflection method must be supplied for this target.")
                by_task.setdefault((row.day, row.study_target_id), (key, method.version))
            if not by_task:
                return result
            annotated = []
            for task in result:
                key = ((to_jst(task.start_at).date(), task.chunk.study_target_id)
                       if mode == PlanningTimeMode.DETAILED else (task.study_date, task.study_target_id))
                method = by_task.pop(key, None)
                annotated.append(replace(task, reflection_method=method) if method else task)
            return tuple(annotated)

        def validate_output(output):
            result = validate_allocations(output)
            if minimum_progress:
                actual = {}
                for row in output.allocations:
                    actual[row.study_target_id] = actual.get(row.study_target_id, 0) + row.amount
                missing = {target: amount for target, amount in minimum_progress.items()
                           if actual.get(target, 0) < amount}
                if missing:
                    raise AIStudyWorkloadError(f"Weekly deadline progress is too low. Minimum amounts by target: {missing}.")
            return result

        payload = build_payload(
            candidates=candidates,
            targets=prepared.source.study_targets,
            policies=prepared.source.learning_policies,
            goals=prepared.source.goals,
            days=days,
            mode=mode,
            daily_target=prepared.source.daily_target_minutes
            if mode == PlanningTimeMode.DAILY_TARGET
            and prepared.source.weekend_target_minutes in (None, prepared.source.daily_target_minutes)
            else None,
            slots=prepared.free_slots,
            completed=prepared.source.theme_completed_minutes_by_target,
            required_target_ids=required_target_ids,
            already_scheduled_target_ids=fixed_ids,
            fixed_items=prepared.fixed_plan_items,
            workload=workload,
            weekly_progress=tuple(p.payload() for p in (progress or {}).values()),
        )
        payload["session_history"] = {
            str(target): [day.isoformat() for day in sorted(history)[-14:]]
            for target, history in (prepared.session_days or {}).items()
        }
        payload["ranged_session_quotas"] = {
            str(target.id): [
                {"dates": [day.isoformat() for day in window.days], "count": window.count}
                for window in session_windows(
                    target, session_days, (prepared.session_days or {}).get(target.id, set()),
                    set(next(c.eligible_days for c in candidates if c.target_id == target.id and c.study_cycle is not None)),
                ) if window.required
            ]
            for target in prepared.source.study_targets
            if any(c.target_id == target.id and c.study_cycle is not None for c in candidates)
        }
        payload["reference_allocations"] = [
            row.model_dump(mode="json", exclude={"reflection_method_id"}) for row in reference.allocations
        ] if reference else []
        payload["minimum_weekly_amount_by_target"] = minimum_progress
        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

        def checkpoint_json(output):
            return json.dumps(
                {
                    "output": output.model_dump(mode="json"),
                    "snapshot": prepared.snapshot,
                    "payload_hash": payload_hash,
                    "reference_at": to_db_utc(prepared.reference_time),
                    "reflection_methods": {str(key): method.version for key, method in methods.items()
                                           if any(row.reflection_method_id == key for row in output.allocations)},
                },
                ensure_ascii=False,
            )

        current_attempt = self._attempt_repository.get_by_id(participant_id, attempt_id)
        if current_attempt and current_attempt.stage == AttemptStage.SCHEDULING:
            checkpoint = self._load_day_checkpoint(participant_id, attempt_id)
            if (
                checkpoint["snapshot"] != prepared.snapshot
                or checkpoint["payload_hash"] != payload_hash
            ):
                raise PlanningDataChangedError(
                    "Planning context changed before resuming allocation"
                )
            output = DayPlanningOutput.model_validate(checkpoint["output"])
            methods = load_methods() if checkpoint.get("reflection_methods") else {}
            return attach_methods(output, validate_output(output), checkpoint.get("reflection_methods", {}))

        def save_without_ai(output, reason):
            result = validate_output(output)
            with transaction(self._db_path, immediate=True) as connection:
                current = (
                    PlanGenerationAttemptRepository.assert_in_progress_in_transaction(
                        connection,
                        participant_id=participant_id,
                        attempt_id=attempt_id,
                        expected_stage=AttemptStage.AI_PLANNING,
                    )
                )
                PlanGenerationAttemptRepository.assert_source_version_in_transaction(
                    connection, participant_id=participant_id, attempt=current
                )
                assert_plan_snapshot(connection, participant_id, prepared.snapshot)
                connection.execute(
                    """INSERT INTO ai_interactions
                    (participant_id, attempt_id, operation_type, created_at, prompt_version, model_name, status, request_status, error_type, structured_output_json)
                    VALUES (?, ?, 'PLANNING_GENERATION', ?, ?, '', 'SKIPPED', 'SKIPPED', ?, ?)""",
                    (
                        participant_id,
                        attempt_id,
                        to_db_utc(now),
                        DAY_PLANNING_PROMPT_VERSION,
                        reason,
                        checkpoint_json(output),
                    ),
                )
                PlanGenerationAttemptRepository.advance_stage_in_transaction(
                    connection,
                    participant_id=participant_id,
                    attempt_id=attempt_id,
                    next_stage=AttemptStage.SCHEDULING,
                    now=now,
                )
            return result

        if not candidates or (mode == PlanningTimeMode.DETAILED and not prepared.free_slots):
            empty = DayPlanningOutput(allocations=[])
            return save_without_ai(empty, "NO_ALLOCATABLE_WORK")
        try:
            generator = self._day_generator()
        except AIGenerationError:
            with transaction(self._db_path) as connection:
                connection.execute(
                    """INSERT INTO ai_interactions
                    (participant_id, attempt_id, operation_type, created_at, prompt_version, model_name, status, request_status, error_type)
                    VALUES (?, ?, 'PLANNING_GENERATION', ?, ?, '', 'FAILED', 'CONFIG_ERROR', 'AI_CONFIGURATION')""",
                    (
                        participant_id,
                        attempt_id,
                        to_db_utc(now),
                        DAY_PLANNING_PROMPT_VERSION,
                    ),
                )
            raise
        feedback = None
        for index in range(2):
            with transaction(self._db_path) as connection:
                current = (
                    PlanGenerationAttemptRepository.assert_in_progress_in_transaction(
                        connection,
                        participant_id=participant_id,
                        attempt_id=attempt_id,
                        expected_stage=AttemptStage.AI_PLANNING,
                    )
                )
                PlanGenerationAttemptRepository.assert_source_version_in_transaction(
                    connection, participant_id=participant_id, attempt=current
                )
                assert_plan_snapshot(connection, participant_id, prepared.snapshot)
            interaction_id = self._ai_interaction_repository.start_for_attempt(
                participant_id=participant_id,
                attempt_id=attempt_id,
                prompt_version=DAY_PLANNING_PROMPT_VERSION,
                model_name=generator.model_name,
                now=now,
            )
            output = None
            try:
                methods = load_methods()
                request_payload = payload
                if methods:
                    request_payload = payload | {"reflection_methods": [
                        {"id": item.key, "target_id": item.target_id, "text": item.content} for item in methods.values()
                    ]}
                output = generator.generate_days(request_payload, correction_feedback=feedback)
                with transaction(self._db_path) as connection:
                    current = PlanGenerationAttemptRepository.assert_in_progress_in_transaction(
                        connection,
                        participant_id=participant_id,
                        attempt_id=attempt_id,
                        expected_stage=AttemptStage.AI_PLANNING,
                    )
                    PlanGenerationAttemptRepository.assert_source_version_in_transaction(
                        connection, participant_id=participant_id, attempt=current
                    )
                    assert_plan_snapshot(connection, participant_id, prepared.snapshot)
                result = attach_methods(output, validate_output(output))
                self._checkpoint_repository.record_planning_ai_success(
                    participant_id=participant_id,
                    attempt_id=attempt_id,
                    interaction_id=interaction_id,
                    structured_output_json=checkpoint_json(output),
                    now=now,
                )
                return result
            except AIOutputInvalidError as exc:
                self._safe_fail_ai_interaction(
                    participant_id=participant_id,
                    interaction_id=interaction_id,
                    error_type=self._error_type(exc),
                )
                if index == 1:
                    # Provider responses remain recorded as failed. A locally
                    # validated allocation can recover semantic scheduling
                    # failures without asking the learner to generate again.
                    known = {c.id: c.target_id for c in candidates}
                    if (reference is not None and output is not None
                        and all(known.get(row.candidate_id) == row.study_target_id for row in output.allocations)):
                        return save_without_ai(reference, "VALIDATED_REFERENCE_FALLBACK")
                    raise
                feedback = str(exc)
            except Exception as exc:
                self._safe_fail_ai_interaction(
                    participant_id=participant_id,
                    interaction_id=interaction_id,
                    error_type=self._error_type(exc),
                )
                raise
            finally:
                metadata = getattr(generator, "last_request_metadata", {})
                with transaction(self._db_path) as connection:
                    connection.execute(
                        """UPDATE ai_interactions SET request_status=?, provider_id=?, usage_json=?
                        WHERE id=? AND participant_id=? AND attempt_id=?""",
                        (
                            metadata.get("request_status"),
                            metadata.get("provider_id"),
                            metadata.get("usage_json"),
                            interaction_id,
                            participant_id,
                            attempt_id,
                        ),
                    )
        raise AIOutputInvalidError("No valid allocation")

    # =====================================================
    # Public API
    # =====================================================

    def preview(
        self, *, participant_id: str, operation_type: PlanOperationType, now: datetime,
        started_at: datetime | None = None,
    ) -> PlanPreflight:
        """Check current settings without creating an Attempt or calling AI."""
        unrecorded = ()
        if started_at is None and operation_type != PlanOperationType.INITIAL:
            unrecorded = tuple(self._study_result_repository.find_material_unrecorded_started(
                participant_id=participant_id, now=now, include_configured_themes=True,
            ))
        effective = self._replan_rules.effective_from(operation_type=operation_type, now=started_at or now)
        prepared = self._prepare_context(
            participant_id=participant_id, operation_type=operation_type,
            effective_from=effective, reference_time=now,
        )
        if prepared.source.time_mode is None:
            return PlanPreflight(("学習計画で時間設定方法を選んでください。",), blocked=True)
        try:
            self._session_candidates(prepared)
        except SchedulingFailedError as exc:
            return PlanPreflight((str(exc),), blocked=True)
        if prepared.source.time_mode != PlanningTimeMode.DETAILED:
            _, _, messages = self._daily_preflight(prepared)
            return PlanPreflight(messages, unrecorded_material=unrecorded)

        strict = {goal.id for goal in prepared.source.goals}
        try:
            baseline = self._analyze_feasibility(prepared=prepared, strict_goal_ids=strict)
            warnings = self._deadline_warnings(baseline, prepared.effective_from)
            if warnings:
                coverage_warnings = self._coverage_capacity_warnings(prepared)
                if coverage_warnings:
                    return PlanPreflight(coverage_warnings, blocked=True)
                return PlanPreflight((*warnings, "期限の条件を選ぶか、学習内容・勉強できる時間を見直してください。"),
                                     unrecorded_material=unrecorded)
            mandatory_chunks, _, _ = self._mandatory_preflight(prepared=prepared, strict_goal_ids=strict)
            coverage_warnings = self._coverage_capacity_warnings(prepared, mandatory_chunks)
            if coverage_warnings:
                return PlanPreflight(coverage_warnings, blocked=True)
        except SchedulingFailedError as exc:
            return PlanPreflight((str(exc),), blocked=True)
        return PlanPreflight(unrecorded_material=unrecorded)

    @staticmethod
    def _deadline_label(deadline: datetime) -> str:
        local = to_jst(deadline)
        if local.time() == time.min:
            return f"{local.date() - timedelta(days=1):%m/%d}まで"
        return f"{local:%m/%d %H:%M}まで"

    @classmethod
    def _deadline_warnings(cls, feasibility: FeasibilityResult, effective_from: datetime) -> tuple[str, ...]:
        return tuple(
            f"{cls._deadline_label(row.deadline_at)}に必要な作業は推定{row.cumulative_required_minutes}分、"
            f"登録された空き時間は{row.cumulative_available_minutes}分。"
            f"あと少なくとも{row.cumulative_shortage_minutes}分必要です。"
            + ("計画の適用時点では締切を過ぎています。" if row.deadline_at <= effective_from else "")
            for row in feasibility.deadline_snapshots if not row.feasible
        )

    def _placement_warning(self, prepared: _PreparedContext, chunks: Sequence[WorkChunk]) -> str:
        deadlines = sorted({min(c.must_finish_before or prepared.horizon_end, prepared.horizon_end) for c in chunks})
        for deadline in deadlines:
            needed = sum(c.scheduled_duration_minutes for c in chunks
                         if min(c.must_finish_before or prepared.horizon_end, prepared.horizon_end) <= deadline)
            available = sum(max(0, int((min(slot.end_at, deadline) - slot.start_at).total_seconds() // 60))
                            for slot in prepared.free_slots)
            if needed > available:
                return (
                    f"{self._deadline_label(deadline)}に必要な予定時間は{needed}分、"
                    f"登録された空き時間は{available}分。あと{needed - available}分必要です。"
                    "締切・学習できる時間・学習量を見直してください。"
                )
        for chunk in chunks:
            deadline = min(chunk.must_finish_before or prepared.horizon_end, prepared.horizon_end)
            earliest = max(chunk.not_before or prepared.effective_from, prepared.effective_from)
            longest = max((max(0, int((min(slot.end_at, deadline) - max(slot.start_at, earliest)).total_seconds() // 60))
                           for slot in prepared.free_slots), default=0)
            if chunk.scheduled_duration_minutes > longest:
                title = next(t.title for t in prepared.source.study_targets if t.id == chunk.study_target_id)
                return (
                    f"「{title}」の{chunk.scheduled_duration_minutes}分の作業を配置できませんでした。"
                    f"期限までの最長の連続した空き枠は{longest}分です。"
                    "学習できる時間や1単位の所要時間、締切を見直してください。"
                )
        return (
            "必須の作業を登録された空き枠に配置できる案が見つかりませんでした。"
            "締切、学習量、空き枠の分断や固定予定を見直してください。"
        )

    def generate(
        self,
        *,
        participant_id: str,
        operation_type: PlanOperationType,
        now: datetime,
        expected_state: tuple[int, int] | None = None,
    ) -> PlanGenerationPipelineResult:
        """
        Plan生成を開始する。

        全GoalをSTRICTにして可能なら、
        そのまま最後まで生成する。

        不可能なら、
        AWAITING_GOAL_DECISIONで止める。
        """

        ensure_aware(
            now
        )

        participant_id = (
            participant_id.strip()
        )

        if not participant_id:
            raise DomainValidationError(
                "participant_id "
                "must not be empty"
            )

        active = self._attempt_repository.get_current_in_progress(participant_id)
        if active is not None and active.stage == AttemptStage.SCHEDULING and active.operation_type == operation_type and now - active.updated_at < self._stale_after:
            return self.resume_scheduling(participant_id=participant_id, attempt_id=active.id, now=now)

        effective_from = (
            self._replan_rules
            .effective_from(
                operation_type=(
                    operation_type
                ),
                now=now,
            )
        )

        attempt = (
            self
            ._attempt_service
            .start(
                participant_id=(
                    participant_id
                ),
                operation_type=(
                    operation_type
                ),
                now=now,
                expected_state=expected_state,
                stale_after=(
                    self._stale_after
                ),
            )
        )

        try:
            prepared = (
                self._prepare_context(
                    participant_id=(
                        participant_id
                    ),
                    operation_type=(
                        operation_type
                    ),
                    effective_from=(
                        effective_from
                    ),
                    reference_time=now,
                )
            )

            all_goal_ids = {
                goal.id
                for goal
                in prepared.source.goals
            }

            if prepared.source.time_mode is None:
                raise SourceDataIncompleteError(
                    "学習計画で時間設定方法を選んでください。"
                )

            if prepared.source.time_mode != PlanningTimeMode.DETAILED:
                return self._generate_daily_plan(
                    participant_id=participant_id,
                    attempt=attempt,
                    prepared=prepared,
                    strict_goal_ids=all_goal_ids,
                    now=now,
                )

            # --------------------------------------
            # Baseline:
            # 全Goal STRICT
            # --------------------------------------

            baseline = (
                self._analyze_feasibility(
                    prepared=prepared,
                    strict_goal_ids=(
                        all_goal_ids
                    ),
                )
            )

            next_stage = (
                self
                ._attempt_service
                .record_baseline(
                    participant_id=(
                        participant_id
                    ),
                    attempt_id=(
                        attempt.id
                    ),
                    result=baseline,
                    now=now,
                )
            )

            # --------------------------------------
            # ユーザー判断が必要
            # --------------------------------------

            if (
                next_stage
                == AttemptStage
                .AWAITING_GOAL_DECISION
            ):
                return (
                    PlanGenerationPipelineResult(
                        attempt_id=(
                            attempt.id
                        ),
                        stage=(
                            AttemptStage
                            .AWAITING_GOAL_DECISION
                        ),
                        feasibility=(
                            baseline
                        ),
                    )
                )

            # --------------------------------------
            # all STRICT
            # --------------------------------------

            return (
                self
                ._run_after_goal_decision(
                    participant_id=(
                        participant_id
                    ),
                    attempt=attempt,
                    prepared=prepared,
                    strict_goal_ids=(
                        all_goal_ids
                    ),
                    best_effort_goal_ids=set(),
                    final_feasibility=(
                        baseline
                    ),
                    now=now,
                )
            )

        except Exception as exc:
            latest = self._attempt_repository.get_by_id(participant_id, attempt.id)
            if latest is not None and latest.status == AttemptStatus.SUCCEEDED:
                return self._completed_result(latest)
            self._safe_fail_attempt(
                participant_id=(
                    participant_id
                ),
                attempt_id=(
                    attempt.id
                ),
                error_type=(
                    self._error_type(
                        exc
                    )
                ),
                now=now,
            )

            raise

    def continue_after_goal_decision(
        self,
        *,
        participant_id: str,
        attempt_id: int,
        goal_modes: Mapping[
            int,
            GoalMode,
        ],
        now: datetime,
    ) -> PlanGenerationPipelineResult:
        """
        AWAITING_GOAL_DECISIONから再開する。

        goal_modes例:

        {
            1: GoalMode.STRICT,
            2: GoalMode.BEST_EFFORT,
        }
        """

        ensure_aware(
            now
        )

        attempt = (
            self
            ._attempt_repository
            .get_by_id(
                participant_id,
                attempt_id,
            )
        )

        if attempt is None:
            raise AttemptNotActiveError(
                "Attempt not found"
            )

        if (
            attempt.stage
            != AttemptStage
            .AWAITING_GOAL_DECISION
        ):
            raise AttemptStageError(
                "continue_after_goal_decision "
                "requires "
                "AWAITING_GOAL_DECISION"
            )

        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise AttemptNotActiveError(
                "この計画生成Attemptは既に終了しています。"
            )

        current_version = ParticipantRepository(
            self._db_path
        ).get_planning_data_version(participant_id)

        if current_version != attempt.source_planning_data_version:
            self._safe_fail_attempt(
                participant_id=participant_id,
                attempt_id=attempt_id,
                error_type="PLANNING_DATA_CHANGED",
                now=now,
            )

            raise PlanningDataChangedError(
                "計画生成の開始後に学習設定が変更されました。"
                "新しい設定で計画を作り直してください。"
            )

        # REPLAN_NOWのeffective_fromを
        # ユーザー回答時刻から再計算すると
        # 計画開始時刻がズレる。
        #
        # Attempt.started_atを基準にする。
        effective_from = (
            self._replan_rules
            .effective_from(
                operation_type=(
                    attempt.operation_type
                ),
                now=(
                    attempt.started_at
                ),
            )
        )

        prepared = (
            self._prepare_context(
                participant_id=(
                    participant_id
                ),
                operation_type=(
                    attempt.operation_type
                ),
                effective_from=(
                    effective_from
                ),
                reference_time=now,
            )
        )

        expected_goal_ids = {
            goal.id
            for goal
            in prepared.source.goals
        }

        actual_goal_ids = set(
            goal_modes
        )

        if (
            expected_goal_ids
            != actual_goal_ids
        ):
            raise DomainValidationError(
                "goal_modes must contain "
                "exactly all Goal IDs"
            )

        strict_goal_ids = {
            goal_id
            for goal_id, mode
            in goal_modes.items()
            if mode == GoalMode.STRICT
        }

        best_effort_goal_ids = (
            expected_goal_ids
            - strict_goal_ids
        )

        # baselineを再計算。
        # Source Dataが変わっていれば
        # checkpoint時にversion checkで止まる。
        baseline = (
            self._analyze_feasibility(
                prepared=prepared,
                strict_goal_ids=(
                    expected_goal_ids
                ),
            )
        )

        final_feasibility = (
            self._analyze_feasibility(
                prepared=prepared,
                strict_goal_ids=(
                    strict_goal_ids
                ),
            )
        )

        if not (
            final_feasibility
            .strict_set_feasible
        ):
            # 選び直せるよう、
            # AttemptをFAILEDにしない。
            raise (
                DeadlineSelectionInfeasibleError(
                    "selected STRICT Goal set is still infeasible",
                    details=" ".join(self._deadline_warnings(final_feasibility, prepared.effective_from)),
                )
            )

        try:
            (
                self
                ._attempt_service
                .record_user_selection(
                    participant_id=(
                        participant_id
                    ),
                    attempt_id=(
                        attempt_id
                    ),
                    baseline_goal_results=(
                        baseline.goal_results
                    ),
                    goal_modes=(
                        goal_modes
                    ),
                    final_result=(
                        final_feasibility
                    ),
                    now=now,
                )
            )

            return (
                self
                ._run_after_goal_decision(
                    participant_id=(
                        participant_id
                    ),
                    attempt=attempt,
                    prepared=prepared,
                    strict_goal_ids=(
                        strict_goal_ids
                    ),
                    best_effort_goal_ids=(
                        best_effort_goal_ids
                    ),
                    final_feasibility=(
                        final_feasibility
                    ),
                    now=now,
                )
            )

        except (DeadlineSelectionInfeasibleError, AttemptStageError, AttemptNotActiveError):
            raise

        except Exception as exc:
            latest = self._attempt_repository.get_by_id(participant_id, attempt.id)
            if latest is not None and latest.status == AttemptStatus.SUCCEEDED:
                return self._completed_result(latest)
            self._safe_fail_attempt(
                participant_id=(
                    participant_id
                ),
                attempt_id=(
                    attempt_id
                ),
                error_type=(
                    self._error_type(
                        exc
                    )
                ),
                now=now,
            )

            raise

    def _load_day_checkpoint(self, participant_id: str, attempt_id: int) -> dict:
        connection = connect(self._db_path)
        try:
            row = connection.execute(
                """SELECT structured_output_json FROM ai_interactions
                WHERE participant_id=? AND attempt_id=? AND prompt_version IN (?, 'planning-days-v7')
                AND status IN ('SUCCEEDED','SKIPPED') ORDER BY id DESC LIMIT 1""",
                (participant_id, attempt_id, DAY_PLANNING_PROMPT_VERSION),
            ).fetchone()
            if row is None:
                older = connection.execute(
                    """SELECT 1 FROM ai_interactions
                       WHERE participant_id=? AND attempt_id=?
                         AND prompt_version LIKE 'planning-days-%'
                         AND status IN ('SUCCEEDED','SKIPPED') LIMIT 1""",
                    (participant_id, attempt_id),
                ).fetchone()
                if older is not None:
                    raise PlanningDataChangedError("Planning rules changed since the saved allocation")
                raise AIOutputInvalidError("No resumable allocation checkpoint")
            return json.loads(row["structured_output_json"])
        finally:
            connection.close()

    def resume_scheduling(self, *, participant_id: str, attempt_id: int, now: datetime):
        attempt = self._attempt_repository.get_by_id(participant_id, attempt_id)
        if attempt is None:
            raise AttemptNotActiveError("Attempt not found")
        if attempt.status == AttemptStatus.SUCCEEDED:
            return self._completed_result(attempt)
        if (
            attempt.stage != AttemptStage.SCHEDULING
            or attempt.status != AttemptStatus.IN_PROGRESS
        ):
            raise AttemptStageError("Attempt is not resumable")
        try:
            checkpoint = self._load_day_checkpoint(participant_id, attempt_id)
            if (
                ParticipantRepository(self._db_path).get_planning_data_version(
                    participant_id
                )
                != attempt.source_planning_data_version
            ):
                raise PlanningDataChangedError(
                    "Study settings changed since allocation"
                )
            effective = self._replan_rules.effective_from(
                operation_type=attempt.operation_type, now=attempt.started_at
            )
            prepared = self._prepare_context(
                participant_id=participant_id,
                operation_type=attempt.operation_type,
                effective_from=effective,
                reference_time=from_db_utc(checkpoint["reference_at"]),
            )
            if (
                prepared.snapshot != checkpoint["snapshot"]
                or now >= prepared.horizon_end
                or now - attempt.updated_at >= self._stale_after
            ):
                raise PlanningDataChangedError(
                    "Planning context changed since allocation"
                )
            if prepared.source.time_mode != PlanningTimeMode.DETAILED:
                return self._generate_daily_plan(
                    participant_id=participant_id,
                    attempt=attempt,
                    prepared=prepared,
                    strict_goal_ids={g.id for g in prepared.source.goals},
                    now=now,
                )
            connection = connect(self._db_path)
            try:
                decisions = connection.execute(
                    "SELECT goal_id, mode FROM plan_goal_decisions WHERE attempt_id=?",
                    (attempt_id,),
                ).fetchall()
            finally:
                connection.close()
            strict = {
                int(row["goal_id"])
                for row in decisions
                if row["mode"] == GoalMode.STRICT.value
            }
            best_effort = {
                int(row["goal_id"])
                for row in decisions
                if row["mode"] == GoalMode.BEST_EFFORT.value
            }
            if strict | best_effort != {g.id for g in prepared.source.goals}:
                raise AIOutputInvalidError("Missing saved goal decisions")
            feasibility = self._analyze_feasibility(
                prepared=prepared, strict_goal_ids=strict
            )
            return self._run_after_goal_decision(
                participant_id=participant_id,
                attempt=attempt,
                prepared=prepared,
                strict_goal_ids=strict,
                best_effort_goal_ids=best_effort,
                final_feasibility=feasibility,
                now=now,
            )
        except Exception as exc:
            # Another rerun may have finished the same checkpoint concurrently.
            latest = self._attempt_repository.get_by_id(participant_id, attempt_id)
            if latest is not None and latest.status == AttemptStatus.SUCCEEDED:
                return self._completed_result(latest)
            self._safe_fail_attempt(
                participant_id=participant_id,
                attempt_id=attempt_id,
                error_type=self._error_type(exc),
                now=now,
            )
            raise

    def _completed_result(self, attempt: PlanGenerationAttempt):
        plan = next(
            (
                p
                for p in self._plan_repository.list_by_participant(
                    attempt.participant_id
                )
                if p.id == attempt.resulting_plan_id
            ),
            None,
        )
        if plan is None:
            raise AttemptNotActiveError("Completed plan not found")
        return PlanGenerationPipelineResult(
            attempt_id=attempt.id, stage=AttemptStage.SCHEDULING, plan=plan
        )

    # =====================================================
    # Main pipeline after Goal decision
    # =====================================================

    def _mandatory_preflight(
        self,
        *,
        prepared: _PreparedContext,
        strict_goal_ids: set[int],
    ) -> tuple[list[WorkChunk], tuple[WorkChunk, ...], ScheduleResult]:
        preferred_chunk_minutes = {
            target.id: max(
                30,
                scheduled_duration_minutes(
                    target.estimated_minutes_per_unit
                )
                if (
                    target.kind
                    == StudyTargetKind.MATERIAL
                    and target.estimated_minutes_per_unit
                    is not None
                )
                else 0,
            )

            for target
            in prepared.source.study_targets
        }

        # ------------------------------------------
        # carried USER_MODIFIEDを
        # WorkChunk側のreserved workとして表現
        # ------------------------------------------

        reserved_chunks = (
            self
            ._reserved_chunks_from_carry_forward(
                carried_items=(
                    prepared.carried_items
                ),
                study_targets=(
                    prepared
                    .source
                    .study_targets
                ),
                theme_completed_minutes_by_target=(
                    prepared
                    .source
                    .theme_completed_minutes_by_target
                ),
            )
        )

        # ------------------------------------------
        # STRICT deadline mandatory work
        # ------------------------------------------

        # The current learning-settings screen also stores a material deadline
        # directly on the StudyTarget, independently of legacy Goal records.
        target_deadlines = {
            target.id: datetime.combine(
                target.deadline_date + timedelta(days=1), time.min, JST
            )
            for target in prepared.source.study_targets
            if target.kind == StudyTargetKind.MATERIAL
            and not uses_sessions(target)
            and target.deadline_date is not None
            and target.deadline_date < to_jst(prepared.horizon_end).date()
        }
        mandatory_segments = list(prepared.work_segments)
        for target in prepared.source.study_targets:
            if target.id not in target_deadlines:
                continue
            existing = [
                segment
                for segment in mandatory_segments
                if segment.study_target_id == target.id
            ]
            covered = {
                position
                for segment in existing
                for position in range(segment.range_start, segment.range_end + 1)
            }
            for segment in self._work_segment_builder.build(
                study_targets=[target], goals=[]
            ):
                # Existing goal segments form a prefix of the ordered material path.
                remaining = [
                    position
                    for position in range(segment.range_start, segment.range_end + 1)
                    if position not in covered
                ]
                if remaining:
                    mandatory_segments.append(
                        replace(
                            segment,
                            range_start=remaining[0],
                            range_end=remaining[-1],
                            estimated_minutes=len(remaining)
                            * target.estimated_minutes_per_unit,
                        )
                    )

        mandatory_chunks = self._work_chunk_builder.build_mandatory_deadline_chunks(
            study_targets=(prepared.source.study_targets),
            goals=(prepared.source.goals),
            work_segments=(mandatory_segments),
            target_deadlines=target_deadlines,
            strict_goal_ids={g.id for g in prepared.source.goals
                             if g.id in strict_goal_ids and g.deadline_at <= prepared.horizon_end},
            preferred_chunk_minutes_by_target=(preferred_chunk_minutes),
            not_before=(prepared.effective_from),
        )

        remaining_ids = self._required_target_ids(prepared)
        policy_chunks = (
            self
            ._build_learning_policy_minimum_chunks(
                study_targets=[t for t in prepared.source.study_targets if t.id in remaining_ids],
                learning_policies=(
                    prepared
                    .source
                    .learning_policies
                ),
                theme_completed_minutes_by_target=(
                    prepared
                    .source
                    .theme_completed_minutes_by_target
                ),
                effective_from=(
                    prepared
                    .effective_from
                ),
                horizon_end=(
                    prepared
                    .horizon_end
                ),
                goals=prepared.source.goals,
                existing_mandatory_chunks=(
                    mandatory_chunks
                ),
            )
        )
        mandatory_chunks = (
            tuple(mandatory_chunks)
            + tuple(policy_chunks)
        )

        for chunk in mandatory_chunks:
            if chunk.kind != StudyTargetKind.MATERIAL or chunk.must_finish_before is None:
                continue
            if any(
                item.study_target_id == chunk.study_target_id
                and item.range_start is not None and item.range_end is not None
                and item.range_start <= chunk.range_end and item.range_end >= chunk.range_start
                and item.end_at > chunk.must_finish_before
                for item in prepared.carried_items
            ):
                raise SchedulingFailedError(
                    "締切に必要な作業の固定予定が期限より後にあります。予定または期限条件を見直してください。"
                )

        # reserved USER_MODIFIEDと
        # duplicateしないように除去。
        mandatory_chunks = (
            self
            ._subtract_reserved_material_work(
                chunks=(
                    mandatory_chunks
                ),
                carried_items=(
                    prepared.carried_items
                ),
                study_targets=(
                    prepared
                    .source
                    .study_targets
                ),
            )
        )

        # Material precedence barrier。
        mandatory_chunks = (
            self
            ._apply_reserved_precedence(
                study_targets=prepared.source.study_targets,
                chunks=(
                    mandatory_chunks
                ),
                carried_items=(
                    prepared.carried_items
                ),
            )
        )

        # ------------------------------------------
        # Mandatory Placement preflight
        # ------------------------------------------

        (
            mandatory_chunks,
            mandatory_schedule,
        ) = (
            self
            ._schedule_mandatory_with_repair(
                chunks=(
                    mandatory_chunks
                ),
                free_slots=(
                    prepared.free_slots
                ),
                study_targets=(
                    prepared
                    .source
                    .study_targets
                ),
            )
        )

        if not mandatory_schedule.success:
            raise SchedulingFailedError(
                self._placement_warning(prepared, mandatory_chunks)
            )

        if any(item.study_target_id in target_deadlines and item.end_at > target_deadlines[item.study_target_id]
               for item in prepared.carried_items):
            raise SchedulingFailedError("固定予定が教材の達成期限より後にあります。予定または達成期限を見直してください。")

        all_mandatory_chunks = (
            tuple(
                reserved_chunks
            )
            + tuple(
                mandatory_chunks
            )
        )

        # A necessary capacity check with the minimum grid-sized pause.
        # Existing fixed times and slot boundaries are treated optimistically,
        # so the check only rejects proven shortfalls. Longer indivisible
        # material units are allowed alone and need a separate placement check.
        targets_by_id = {target.id: target for target in prepared.source.study_targets}
        if not any(
            chunk.kind == StudyTargetKind.MATERIAL
            and targets_by_id[chunk.study_target_id].estimated_minutes_per_unit > MAX_CONTINUOUS_STUDY_MINUTES
            for chunk in mandatory_chunks
        ):
            deadlines = sorted({
                min(chunk.must_finish_before or prepared.horizon_end, prepared.horizon_end)
                for chunk in mandatory_chunks
            })
            for deadline in deadlines:
                needed = sum(
                    chunk.scheduled_duration_minutes for chunk in mandatory_chunks
                    if min(chunk.must_finish_before or prepared.horizon_end, prepared.horizon_end) <= deadline
                )
                capacity = sum(
                    maximum_study_minutes(max(0, int(
                        (min(slot.end_at, deadline) - slot.start_at).total_seconds() // 60
                    ))) for slot in prepared.free_slots
                )
                if needed > capacity:
                    raise SchedulingFailedError(
                        f"{self._deadline_label(deadline)}に必要な予定時間は{needed}分です。"
                        f"休憩を含めると学習できる時間は最大{capacity}分で、"
                        f"少なくとも{needed - capacity}分不足しています。"
                        "締切や学習量、学習できる時間を見直してください。"
                    )

        return mandatory_chunks, all_mandatory_chunks, mandatory_schedule

    @staticmethod
    def _required_target_ids(prepared: _PreparedContext) -> set[int]:
        source = prepared.source
        return registered_required_target_ids(
            [target for target in source.study_targets if not uses_sessions(target)],
            source.goals, source.theme_completed_minutes_by_target,
        )

    def _session_candidates(self, prepared: _PreparedContext, *, first_id: int = 1) -> list[Candidate]:
        source = prepared.source
        start = to_jst(prepared.effective_from).date()
        days = tuple(start + timedelta(days=i) for i in range(7))
        if prepared.elapsed_first_day:
            days = days[1:]
        detailed = source.time_mode == PlanningTimeMode.DETAILED
        minimum = 10 if detailed else 5
        if detailed:
            eligible = {to_jst(slot.start_at).date() for slot in prepared.free_slots
                        if slot.duration_minutes >= minimum}
        elif source.time_mode == PlanningTimeMode.DAILY_TARGET:
            eligible = {day for day, minutes in self._study_targets_by_day(prepared).items() if minutes >= minimum}
        else:
            eligible = set(days)
        candidates = []
        for target in source.study_targets:
            if not uses_sessions(target):
                continue
            if target.cadence.pattern == StudyPattern.UNCONFIRMED:
                raise SchedulingFailedError("学習内容の取り組み方を確認してください。")
            worked = (prepared.session_days or {}).get(target.id, set())
            target_eligible = eligible
            if target.kind == StudyTargetKind.MATERIAL:
                unit_minutes = target.estimated_minutes_per_unit
                if detailed:
                    target_eligible = {to_jst(slot.start_at).date() for slot in prepared.free_slots
                                       if slot.duration_minutes >= scheduled_duration_minutes(unit_minutes)}
                elif source.time_mode == PlanningTimeMode.DAILY_TARGET:
                    target_eligible = {day for day, minutes in self._study_targets_by_day(prepared).items()
                                       if minutes >= math.ceil(unit_minutes)}
            windows = session_windows(target, days, worked, target_eligible)
            for window in windows:
                if not window.days or (window.required and window.count > len(window.days)):
                    raise SchedulingFailedError(
                        f"「{target.title}」の予定を確保できません。"
                        "期限・取り組む回数・勉強できる時間を見直してください。"
                    )
            if target.kind == StudyTargetKind.MATERIAL and windows:
                allowed = tuple(sorted({day for window in windows for day in window.days}))
                for cycle, first, last in cycle_ranges(
                    target, (prepared.cycle_progress or {}).get(target.id, {}), len(allowed),
                ):
                    candidate_id = first_id + len(candidates)
                    amount = last - first + 1
                    estimate = amount * unit_minutes
                    chunk = WorkChunk(
                        chunk_id=f"{target.id}:CYCLE:{candidate_id}", study_target_id=target.id,
                        kind=target.kind, estimated_minutes=estimate,
                        scheduled_duration_minutes=scheduled_duration_minutes(estimate),
                        sequence_no=candidate_id, mandatory=False, required_by_goal_ids=(),
                        not_before=prepared.effective_from, range_start=first, range_end=last, study_cycle=cycle,
                    ) if detailed else None
                    candidates.append(Candidate(
                        candidate_id, target.id, amount, unit_minutes, False, allowed[-1],
                        range_start=first, chunk=chunk, actual_deadline=target.deadline_date,
                        study_cycle=cycle, eligible_days=allowed,
                    ))
                continue
            for window in windows:
                for index in range(window.count):
                    candidate_id = first_id + len(candidates)
                    amount = min(50, MAX_CONTINUOUS_STUDY_MINUTES)
                    chunk = WorkChunk(
                        chunk_id=f"{target.id}:SESSION:{candidate_id}", study_target_id=target.id,
                        kind=target.kind, estimated_minutes=float(amount),
                        scheduled_duration_minutes=scheduled_duration_minutes(amount),
                        sequence_no=index, mandatory=False, required_by_goal_ids=(),
                        not_before=prepared.effective_from, theme_minute_start=0, theme_minute_end=amount,
                    ) if detailed else None
                    candidates.append(Candidate(
                        candidate_id, target.id, amount, 1.0, False, window.days[-1], chunk=chunk,
                        actual_deadline=target.deadline_date, session_days=window.days,
                        session_required=window.required, session_minimum=minimum,
                    ))
        return candidates

    @staticmethod
    def _split_session_messages(prepared: _PreparedContext, sessions: Sequence[Candidate]) -> tuple[str, ...]:
        counts = defaultdict(int)
        for candidate in sessions:
            if candidate.session_required:
                counts[candidate.target_id] += 1
        messages = []
        for target in prepared.source.study_targets:
            if target.id not in counts or target.cadence.pattern != StudyPattern.FINISH:
                continue
            remaining = (target.cadence.count or 1) - len((prepared.session_days or {}).get(target.id, ()))
            if counts[target.id] < remaining:
                messages.append(f"「{target.title}」は残り{remaining}回の目安です。今回は{counts[target.id]}回を計画しました。")
        return tuple(messages)

    def _coverage_capacity_warnings(self, prepared, mandatory_chunks=()):
        required = self._required_target_ids(prepared)
        fixed = {item.study_target_id for item in prepared.carried_items}
        covered = {chunk.study_target_id for chunk in mandatory_chunks} | fixed
        targets = [t for t in prepared.source.study_targets if t.id in required - fixed]
        minimum = {t.id: scheduled_duration_minutes(t.estimated_minutes_per_unit)
                   if t.kind == StudyTargetKind.MATERIAL else 10 for t in targets}
        longest = max((slot.duration_minutes for slot in prepared.free_slots), default=0)
        warnings = tuple(
            f"「{t.title}」の学習時間を確保できません。1回に必要な時間は{minimum[t.id]}分、"
            f"連続した空き枠は{longest}分です。学習できる時間や教材1単位の所要時間を見直してください。"
            for t in targets if minimum[t.id] > longest
        )
        if warnings:
            return warnings
        # Optimistic combined lower bound; ignore recovery when long units are
        # present. A failed search by itself does not establish impossibility.
        mandatory_minutes = sum(scheduled_duration_minutes(c.estimated_minutes) for c in mandatory_chunks)
        uncovered = [t for t in targets if t.id not in covered]
        needed = mandatory_minutes + sum(minimum[t.id] for t in uncovered)
        long_indivisible = any(minutes > MAX_CONTINUOUS_STUDY_MINUTES for minutes in minimum.values())
        capacity = sum(slot.duration_minutes if long_indivisible else maximum_study_minutes(slot.duration_minutes)
                       for slot in prepared.free_slots)
        if needed > capacity and uncovered:
            titles = "、".join(t.title for t in uncovered)
            return (f"「{titles}」を含むすべての学習内容の最低限の予定と必須作業には少なくとも{needed}分必要です。"
                    f"利用できる学習時間は最大{capacity}分です。学習できる時間や学習量・休憩のための枠を見直してください。",)
        return ()

    def _run_after_goal_decision(
        self,
        *,
        participant_id: str,
        attempt: PlanGenerationAttempt,
        prepared: _PreparedContext,
        strict_goal_ids: set[int],
        best_effort_goal_ids: set[int],
        final_feasibility: FeasibilityResult,
        now: datetime,
    ) -> PlanGenerationPipelineResult:

        mandatory_chunks, all_mandatory_chunks, mandatory_schedule = self._mandatory_preflight(
            prepared=prepared,
            strict_goal_ids=strict_goal_ids,
        )
        # ------------------------------------------
        # AI②前 Soft allocation context
        # ------------------------------------------

        due_strict_goal_ids = {g.id for g in prepared.source.goals
                               if g.id in strict_goal_ids and g.deadline_at <= prepared.horizon_end}
        optional_goal_ids = best_effort_goal_ids | (strict_goal_ids - due_strict_goal_ids)
        optional_context = (
            self
            ._optional_context_builder
            .build(
                study_targets=(
                    prepared
                    .source
                    .study_targets
                ),
                goals=(
                    prepared
                    .source
                    .goals
                ),
                learning_policies=(
                    prepared
                    .source
                    .learning_policies
                ),
                work_segments=(
                    prepared
                    .work_segments
                ),
                strict_goal_ids=(
                    due_strict_goal_ids
                ),
                best_effort_goal_ids=(
                    optional_goal_ids
                ),
                mandatory_chunks=(
                    all_mandatory_chunks
                ),
                remaining_free_slots=(
                    prepared.free_slots
                ),
                theme_completed_minutes_by_target=(
                    prepared
                    .source
                    .theme_completed_minutes_by_target
                ),
            )
        )

        # ------------------------------------------
        # AI② + optional scheduling
        # ------------------------------------------

        # Offer concrete optional chunks alongside every mandatory chunk. The
        # preflight schedule proves feasibility but never chooses the saved dates.
        optional_output = PlanningOutput(
            allocations=[
                PlanningAllocation(
                    study_target_id=bound.study_target_id,
                    optional_extra_minutes=bound.maximum_optional_minutes,
                    planning_priority_rank=index,
                    reason="candidate",
                )
                for index, bound in enumerate(optional_context.bounds, 1)
            ]
        )
        optional_chunks = self._optional_work_chunk_builder.build(
            output=optional_output,
            study_targets=prepared.source.study_targets,
            learning_policies=prepared.source.learning_policies,
            work_segments=prepared.work_segments,
            strict_goal_ids=due_strict_goal_ids,
            best_effort_goal_ids=optional_goal_ids,
            mandatory_chunks=all_mandatory_chunks,
            not_before=prepared.effective_from,
            theme_completed_minutes_by_target=prepared.source.theme_completed_minutes_by_target,
        )
        optional_chunks = self._apply_reserved_precedence(
            chunks=optional_chunks, carried_items=prepared.carried_items, study_targets=prepared.source.study_targets
        )
        # Determine coverage from remaining registered work, before calendar
        # capacity can filter out any target. Completed work stays excluded.
        start = to_jst(prepared.effective_from).date()
        end = to_jst(prepared.horizon_end).date() - timedelta(days=1)
        remaining_work = daily_candidates(
            prepared.work_segments, prepared.source.study_targets,
            prepared.source.goals, start, end, effective_from=prepared.effective_from,
            theme_completed_minutes_by_target=prepared.source.theme_completed_minutes_by_target,
        )
        required_target_ids = self._required_target_ids(prepared)
        fixed_target_ids = {item.study_target_id for item in prepared.carried_items}
        offered_target_ids = {c.study_target_id for c in (*mandatory_chunks, *optional_chunks)}
        # Optional theme budgets are rounded down to the scheduler grid. A
        # positive remainder below 10 minutes still needs a real session.
        for candidate in remaining_work:
            if candidate.target_id in offered_target_ids | fixed_target_ids or candidate.range_start is not None:
                continue
            remaining_minutes = sum(c.amount for c in remaining_work if c.target_id == candidate.target_id)
            if remaining_minutes >= 10:
                continue
            offset = prepared.source.theme_completed_minutes_by_target.get(candidate.target_id, 0)
            optional_chunks.append(WorkChunk(
                chunk_id=f"{candidate.target_id}:COVERAGE", study_target_id=candidate.target_id,
                kind=StudyTargetKind.THEME, estimated_minutes=float(remaining_minutes),
                scheduled_duration_minutes=scheduled_duration_minutes(remaining_minutes),
                sequence_no=0, mandatory=False, required_by_goal_ids=(),
                not_before=prepared.effective_from, theme_minute_start=offset,
                theme_minute_end=offset + remaining_minutes,
            ))
            offered_target_ids.add(candidate.target_id)
        missing_ids = required_target_ids - offered_target_ids - fixed_target_ids
        if missing_ids:
            physical_warnings = self._coverage_capacity_warnings(prepared, mandatory_chunks)
            if physical_warnings:
                raise SchedulingFailedError(" ".join(physical_warnings))
            titles = "、".join(t.title for t in prepared.source.study_targets if t.id in missing_ids)
            raise SchedulingFailedError(
                f"「{titles}」の学習候補を確保できませんでした。"
                "すべての学習内容を1週間に1回以上配置できるよう、学習できる時間や教材1単位の所要時間を見直してください。"
            )

        candidates = detailed_candidates(
            tuple(chunk for chunk in (*mandatory_chunks, *optional_chunks)
                  if chunk.study_target_id not in {t.id for t in prepared.source.study_targets if uses_sessions(t)}),
            prepared.source.study_targets,
            prepared.source.goals,
            theme_completed_minutes_by_target=prepared.source.theme_completed_minutes_by_target,
        )

        requested = self._study_targets_by_day(prepared)
        progress = self._weekly_progress(prepared, remaining_work, requested)
        fixed_amounts = {}
        fixed_prefixes = {}
        targets_by_id = {t.id: t for t in prepared.source.study_targets}
        for item in prepared.carried_items:
            if item.study_target_id not in progress:
                continue
            if item.range_start is not None:
                amount = item.range_end - item.range_start + 1
                target = targets_by_id[item.study_target_id]
                path = WorkSegmentBuilder._build_material_path(target)
                prefix = path.index(item.range_end) - path.index(target.next_position) + 1
                fixed_prefixes[item.study_target_id] = max(prefix, fixed_prefixes.get(item.study_target_id, 0))
            else:
                amount = item.planned_minutes - item.review_minutes
            fixed_amounts[item.study_target_id] = fixed_amounts.get(item.study_target_id, 0) + amount
        candidates = limit_weekly_candidates(
            candidates, progress, fixed_amounts=fixed_amounts, fixed_prefixes=fixed_prefixes,
        )
        sessions = self._session_candidates(prepared, first_id=max((c.id for c in candidates), default=0) + 1)
        candidates += sessions
        required_target_ids |= {c.target_id for c in sessions}
        validate_covered_target_ids(required_target_ids, {c.target_id for c in candidates} | fixed_target_ids)

        def validate_placement(output, days):
            placements = place_detailed(
                output,
                candidates,
                days,
                prepared.source.study_targets,
                prepared.free_slots,
                prepared.source.theme_completed_minutes_by_target,
                fixed_items=prepared.fixed_plan_items,
            )
            result = self._attempt_service.validate_schedule(
                participant_id=participant_id,
                source_version=attempt.source_planning_data_version,
                effective_from=prepared.effective_from,
                scheduled_chunks=placements,
                study_targets=prepared.source.study_targets,
                goals=prepared.source.goals,
                strict_goal_ids=strict_goal_ids,
                weekly_available_times=prepared.source.weekly_available_times,
                extra_available_times=prepared.source.extra_available_times,
                busy_events=prepared.source.busy_events,
                carried_items=prepared.carried_items,
                theme_completed_minutes_by_target=prepared.source.theme_completed_minutes_by_target,
                now=now,
            )
            if not result.is_valid:
                raise AIPlacementInvalidError(
                    "Final plan validation failed: "
                    + ", ".join(sorted({issue.code for issue in result.issues}))
                )
            validate_detailed_workload(placements, workload, candidates=candidates, already_scheduled=fixed_target_ids)
            validate_covered_target_ids(required_target_ids, {p.chunk.study_target_id for p in placements} | fixed_target_ids)
            return placements

        # The existing mandatory scheduler may pack adjacent slots. If so,
        # try a conservative recovery-aware witness before establishing the
        # study-volume floor. AI retains the original free slots.
        fixed_intervals = fixed_study_intervals(prepared.fixed_plan_items)
        workload_schedule = mandatory_schedule
        if not valid_study_timeline([
            *fixed_intervals, *(placement_interval(p) for p in mandatory_schedule.placements)
        ]):
            witness_slots = recovery_witness_slots(prepared.free_slots, fixed_intervals)
            _, alternative = self._schedule_mandatory_with_repair(
                chunks=mandatory_chunks, free_slots=witness_slots,
                study_targets=prepared.source.study_targets,
            )
            if alternative.success:
                workload_schedule = alternative
        # First construct a coverage-first plan, then retain a higher-volume
        # ordinary allocation if it also passes every final check. The latter
        # preserves useful study volume when minimum-sized rows introduce
        # extra rounding or gaps.
        reference_options = []
        days = tuple(requested)
        for reserve_coverage in (True, False):
            rows = []
            workload = detailed_workload_witness(
                candidates, requested, workload_schedule.remaining_slots,
                mandatory_placements=workload_schedule.placements,
                fixed_items=prepared.fixed_plan_items, paced_target_ids=progress,
                reference_rows=rows, reserve_coverage=reserve_coverage,
                all_slots=prepared.free_slots,
            )
            output = DayPlanningOutput(allocations=rows)
            try:
                validate_target_coverage(output, required_target_ids, fixed_target_ids)
                placed = validate_placement(output, days)
            except AIOutputInvalidError:
                continue
            loads = {day: 0 for day in days}
            for placement in placed:
                loads[to_jst(placement.start_at).date()] += placement.chunk.scheduled_duration_minutes
            excess = sum(max(0, loads[day] - requested[day]) for day in days)
            reference_options.append((workload, rows, excess))
        if reference_options:
            workload, reference_rows, _ = min(reference_options, key=lambda option: (option[2], -option[0].minimum_total))
        else:
            # A failed reference search does not establish impossibility.
            # Keep the ordinary workload requirements for the AI to satisfy.
            reference_rows = []
        if sessions:
            # A capacity witness for divisible legacy work cannot prove session quotas.
            workload = WorkloadRequirement(
                {day: sum(slot.duration_minutes for slot in prepared.free_slots
                          if to_jst(slot.start_at).date() == day) for day in days}, {}, 0,
            )
            reference_rows = []

        scheduled_chunks = self._generate_day_output(
            participant_id=participant_id,
            attempt_id=attempt.id,
            prepared=prepared,
            candidates=candidates,
            now=now,
            validator=validate_placement,
            required_target_ids=required_target_ids,
            workload=workload, progress=progress, reference_rows=reference_rows,
        )
        checked_at = self._clock() if self._clock is not None else now
        if any(placement.start_at < checked_at for placement in scheduled_chunks):
            raise SchedulingFailedError("作成中に予定の開始時刻を過ぎました。もう一度作成してください。")

        # ------------------------------------------
        # PlanValidator + atomic save
        # ------------------------------------------

        plan = (
            self
            ._attempt_service
            .finalize(
                participant_id=(
                    participant_id
                ),
                attempt_id=(
                    attempt.id
                ),
                effective_from=(
                    prepared
                    .effective_from
                ),
                scheduled_chunks=(
                    scheduled_chunks
                ),
                study_targets=(
                    prepared
                    .source
                    .study_targets
                ),
                goals=(
                    prepared
                    .source
                    .goals
                ),
                strict_goal_ids=(
                    strict_goal_ids
                ),
                weekly_available_times=(
                    prepared
                    .source
                    .weekly_available_times
                ),
                extra_available_times=(
                    prepared
                    .source
                    .extra_available_times
                ),
                busy_events=(
                    prepared
                    .source
                    .busy_events
                ),
                carried_items=(
                    prepared
                    .carried_items
                ),
                theme_completed_minutes_by_target=(
                    prepared
                    .source
                    .theme_completed_minutes_by_target
                ),
                now=now,
                expected_snapshot=prepared.snapshot,
                required_target_ids=required_target_ids,
            )
        )

        return (
            PlanGenerationPipelineResult(
                attempt_id=(
                    attempt.id
                ),
                stage=(
                    AttemptStage.SCHEDULING
                ),
                plan=plan,
                feasibility=(
                    final_feasibility
                ),
                preflight_messages=self._split_session_messages(prepared, sessions),
            )
        )

    # =====================================================
    # Context
    # =====================================================

    def _study_targets_by_day(self, prepared: _PreparedContext) -> dict[date, int]:
        start = to_jst(prepared.effective_from).date()
        days = tuple(start + timedelta(days=i) for i in range(7))
        source = prepared.source
        targets = {}
        for day in days:
            reference = source.reference_minutes(day)
            credit = prepared.studied_today_minutes if day == start else 0
            if source.time_mode == PlanningTimeMode.DETAILED:
                credit += sum(
                    item.planned_minutes for item in prepared.fixed_plan_items
                    if item.start_at is not None and to_jst(item.start_at).date() == day
                )
                capacity = sum(
                    maximum_study_minutes(slot.duration_minutes)
                    for slot in prepared.free_slots if to_jst(slot.start_at).date() == day
                )
                targets[day] = min(capacity, max(0, reference - credit))
            else:
                targets[day] = max(0, reference - credit)
        return targets

    def _weekly_progress(self, prepared, candidates, requested):
        end = to_jst(prepared.horizon_end).date() - timedelta(days=1)
        deadlines = sorted({c.actual_deadline for c in candidates if c.actual_deadline and c.actual_deadline > end})
        if not deadlines:
            return {}
        source = prepared.source
        future_by_day = {}
        if source.time_mode == PlanningTimeMode.DETAILED:
            slots = self._free_slot_builder.build(
                window_start=prepared.horizon_end,
                window_end=datetime.combine(deadlines[-1] + timedelta(days=1), time.min, JST),
                weekly_available_times=source.weekly_available_times,
                extra_available_times=source.extra_available_times,
                busy_events=source.busy_events,
                fixed_plan_items=(),
            )
            for slot in slots:
                day = to_jst(slot.start_at).date()
                future_by_day[day] = future_by_day.get(day, 0) + maximum_study_minutes(slot.duration_minutes)
        future_minutes_by_deadline = {}
        day = end + timedelta(days=1)
        total = 0
        for deadline in deadlines:
            while day <= deadline:
                reference = source.reference_minutes(day)
                total += min(reference, future_by_day.get(day, 0)) if source.time_mode == PlanningTimeMode.DETAILED else reference
                day += timedelta(days=1)
            future_minutes_by_deadline[deadline] = total
        return calculate_weekly_progress(
            candidates, end=end, current_minutes=sum(requested.values()),
            future_minutes_by_deadline=future_minutes_by_deadline,
        )

    def _daily_preflight(
        self, prepared: _PreparedContext,
    ) -> tuple[list[Candidate], dict[date, int] | None, tuple[str, ...]]:
        mode = prepared.source.time_mode
        start = to_jst(prepared.effective_from).date()
        end = to_jst(prepared.horizon_end).date() - timedelta(days=1)
        requested = self._study_targets_by_day(prepared)
        candidates = daily_candidates(
            prepared.work_segments,
            prepared.source.study_targets,
            prepared.source.goals,
            start,
            end,
            effective_from=prepared.effective_from,
            recurring_budget=sum(requested.values()),
            theme_completed_minutes_by_target=prepared.source.theme_completed_minutes_by_target,
        )
        daily_target = requested if mode == PlanningTimeMode.DAILY_TARGET else None
        if prepared.carried_items:
            raise UserModifiedConflictError(
                "時刻つきの手動予定を日別計画に安全に引き継げません。"
            )
        messages = []
        for goal in prepared.source.goals:
            if goal.deadline_at <= prepared.effective_from:
                remaining = sum(segment.estimated_minutes for segment in prepared.work_segments
                                if goal.id in segment.required_by_goal_ids)
                if remaining:
                    messages.append(
                        f"「{goal.title}」は当初の期限（{self._deadline_label(goal.deadline_at)}）に間に合わず、"
                        f"見積もり{math.ceil(remaining)}分の作業が残っています。期限後の学習として計画します。"
                    )
        for target in prepared.source.study_targets:
            if target.deadline_date is not None and target.deadline_date < start:
                remaining = sum(c.amount * c.minutes_per_unit for c in candidates if c.target_id == target.id)
                if remaining:
                    messages.append(
                        f"「{target.title}」の達成期限（{target.deadline_date:%m/%d}）は計画の開始日より前です。"
                        f"残り見積もり{math.ceil(remaining)}分を期限後の学習として計画します。"
                    )
        if daily_target is not None:
            days = tuple(start + timedelta(days=i) for i in range(7))
            loads = daily_deadline_loads(candidates, days, requested)
            day, required, capacity = max(loads, key=lambda row: row[1] - row[2])
            if required > capacity:
                count = (day - start).days + 1
                messages.append(
                    f"{day:%m/%d}までの残り{count}日で必要な作業が見積もり{required}分。"
                    f"残りの学習時間の目安は合計{capacity}分なので、"
                    f"合計で少なくとも{required-capacity}分、目安を超えます。"
                    "締切に必要な作業を優先して計画します。"
                )
            indivisible = daily_indivisible_excess(candidates, daily_target)
            if indivisible > max(0, required - capacity):
                messages.append(
                    f"1単位の所要時間から、合計で少なくとも{indivisible}分の目安超過が必要です。"
                )
        else:
            estimate = math.ceil(sum(c.amount * c.minutes_per_unit for c in candidates if not c.recurring))
            if estimate:
                messages.append(f"登録済みの残り作業の所要時間は見積もり{estimate}分です。")
        if daily_target is not None:
            future_deadlines = sorted({c.actual_deadline for c in candidates if c.actual_deadline and c.actual_deadline > end})
            for deadline in future_deadlines:
                count = (deadline - start).days + 1
                required = math.ceil(sum(c.amount * c.minutes_per_unit for c in candidates
                                        if c.actual_deadline and c.actual_deadline <= deadline))
                capacity = sum(
                    prepared.source.reference_minutes(start + timedelta(days=i))
                    for i in range(count)
                ) - min(prepared.source.reference_minutes(start), prepared.studied_today_minutes)
                if required > capacity:
                    messages.append(
                        f"{deadline:%m/%d}までの残り{count}日で必要な作業が見積もり{required}分。"
                        f"残りの学習時間の目安は合計{capacity}分なので、"
                        f"合計で少なくとも{required-capacity}分、目安を超えます。"
                    )
        return candidates, daily_target, tuple(messages)

    def _generate_daily_plan(
        self,
        *,
        participant_id: str,
        attempt: PlanGenerationAttempt,
        prepared: _PreparedContext,
        strict_goal_ids: set[int],
        now: datetime,
    ) -> PlanGenerationPipelineResult:
        mode = prepared.source.time_mode
        assert mode in {
            PlanningTimeMode.DAILY_TARGET,
            PlanningTimeMode.UNSPECIFIED,
        }
        candidates, daily_target, messages = self._daily_preflight(prepared)

        # Daily modes have no projected calendar capacity. Do not create a
        # feasibility snapshot that would imply deadline achievement.
        if attempt.stage == AttemptStage.FEASIBILITY:
            with transaction(self._db_path, immediate=True) as connection:
                current = (
                    PlanGenerationAttemptRepository.assert_in_progress_in_transaction(
                        connection,
                        participant_id=participant_id,
                        attempt_id=attempt.id,
                        expected_stage=AttemptStage.FEASIBILITY,
                    )
                )
                PlanGenerationAttemptRepository.assert_source_version_in_transaction(
                    connection, participant_id=participant_id, attempt=current
                )
                assert_plan_snapshot(connection, participant_id, prepared.snapshot)
                PlanGenerationAttemptRepository.advance_stage_in_transaction(
                    connection,
                    participant_id=participant_id,
                    attempt_id=attempt.id,
                    next_stage=AttemptStage.AI_PLANNING,
                    now=now,
                )

        requested = self._study_targets_by_day(prepared)
        required_target_ids = self._required_target_ids(prepared)
        progress = self._weekly_progress(prepared, candidates, requested)
        candidates = limit_weekly_candidates(candidates, progress)
        sessions = self._session_candidates(prepared, first_id=max((c.id for c in candidates), default=0) + 1)
        candidates += sessions
        required_target_ids |= {c.target_id for c in sessions}
        validate_covered_target_ids(required_target_ids, {c.target_id for c in candidates})
        reference_rows = []
        workload = daily_workload_witness(candidates, requested, paced_target_ids=progress, reference_rows=reference_rows)
        if required_target_ids - {row.study_target_id for row in reference_rows} or workload.minimum_total == 0:
            reference_rows = []
            daily_workload_witness(
                candidates, requested, paced_target_ids=progress, reference_rows=reference_rows,
                reserve_coverage=True,
            )
        if sessions:
            workload = WorkloadRequirement(daily_target, {}, 0) if daily_target else None
            reference_rows = []
        tasks = self._generate_day_output(
            participant_id=participant_id,
            attempt_id=attempt.id,
            prepared=prepared,
            candidates=candidates,
            now=now,
            required_target_ids=required_target_ids,
            workload=workload, progress=progress, reference_rows=reference_rows,
            validator=lambda output, days: allocate_daily(
                output,
                candidates,
                days,
                prepared.source.study_targets,
                daily_target,
                prepared.source.theme_completed_minutes_by_target,
                workload=workload,
            ),
        )
        checked_day = to_jst(self._clock() if self._clock is not None else now).date()
        if any(task.study_date < checked_day for task in tasks):
            raise SchedulingFailedError("作成中に日付が変わりました。もう一度作成してください。")

        plan = self._plan_repository.save_generated_daily_plan_atomic(
            participant_id=participant_id,
            attempt_id=attempt.id,
            effective_from=prepared.effective_from,
            horizon_end=prepared.horizon_end,
            tasks=tasks,
            expected_snapshot=prepared.snapshot,
            required_target_ids=required_target_ids,
            time_mode=mode,
            daily_target_minutes=(
                prepared.source.daily_target_minutes
                if mode == PlanningTimeMode.DAILY_TARGET
                else None
            ),
            weekend_target_minutes=(
                prepared.source.weekend_target_minutes
                if mode == PlanningTimeMode.DAILY_TARGET
                else None
            ),
            now=now,
        )
        return PlanGenerationPipelineResult(
            attempt_id=attempt.id,
            stage=AttemptStage.SCHEDULING,
            plan=plan,
            preflight_messages=(*messages, *self._split_session_messages(prepared, sessions)),
        )

    def _prepare_context(
        self,
        *,
        participant_id: str,
        operation_type: PlanOperationType,
        effective_from: datetime,
        reference_time: datetime,
    ) -> _PreparedContext:

        connection = connect(self._db_path)
        try:
            snapshot = plan_snapshot(connection, participant_id)
        finally:
            connection.close()

        source = (
            self._load_source_data(
                participant_id
            )
        )

        horizon_end = (
            self._horizon_end(
                effective_from
            )
        )

        carried_items = (
            self._collect_carry_forward(
                participant_id=(
                    participant_id
                ),
                operation_type=(
                    operation_type
                ),
                source=source,
                reference_time=(
                    reference_time
                ),
                effective_from=(
                    effective_from
                ),
                horizon_end=(
                    horizon_end
                ),
            )
        )

        fixed_plan_items = tuple(
            item.to_plan_item(
                plan_id=1,
                temporary_id=index,
            )
            for index, item
            in enumerate(
                carried_items,
                start=1,
            )
        )

        free_slots = (
            tuple(
                self._free_slot_builder.build(
                window_start=(
                    effective_from
                ),
                window_end=(
                    horizon_end
                ),
                weekly_available_times=(
                    source
                    .weekly_available_times
                ),
                extra_available_times=(
                    source
                    .extra_available_times
                ),
                busy_events=(
                    source.busy_events
                ),
                fixed_plan_items=(
                    fixed_plan_items
                ),
            )
            )
            if source.time_mode == PlanningTimeMode.DETAILED
            else ()
        )

        work_segments = tuple(
            self
            ._work_segment_builder
            .build(
                study_targets=(
                    [target for target in source.study_targets if not uses_sessions(target)]
                ),
                goals=source.goals,
                theme_completed_minutes_by_target=(
                    source
                    .theme_completed_minutes_by_target
                ),
            )
        )

        local_start = to_jst(effective_from)
        midnight = datetime.combine(local_start.date(), time.min, JST)
        elapsed_first_day = (
            source.time_mode == PlanningTimeMode.DETAILED
            and to_jst(reference_time).date() == local_start.date()
            and midnight < reference_time
            and not any(to_jst(slot.start_at).date() == local_start.date() for slot in free_slots)
            and bool(self._free_slot_builder.build(
                window_start=midnight, window_end=reference_time,
                weekly_available_times=source.weekly_available_times,
                extra_available_times=source.extra_available_times,
                busy_events=source.busy_events, fixed_plan_items=(),
            ))
        )

        studied_today_minutes = 0
        if to_jst(effective_from).date() == to_jst(reference_time).date():
            carried_ids = {item.source_plan_item_id for item in carried_items}
            for result in self._study_result_repository.list_day_results(
                participant_id=participant_id, day=to_jst(reference_time).date(),
            ):
                if result.status == StudyResultStatus.NOT_DONE or result.plan_item_id in carried_ids:
                    continue
                if result.actual_minutes is not None:
                    studied_today_minutes += result.actual_minutes
                    continue
                item = self._study_result_repository.get_plan_item(
                    participant_id=participant_id, plan_item_id=result.plan_item_id,
                )
                if item is None:
                    continue
                if result.status == StudyResultStatus.COMPLETED:
                    studied_today_minutes += item.planned_minutes
                elif (
                    item.range_start is not None and item.range_end is not None
                    and result.actual_end_position is not None
                ):
                    fraction = min(1, max(0, (result.actual_end_position - item.range_start + 1)
                                           / (item.range_end - item.range_start + 1)))
                    studied_today_minutes += math.floor(item.planned_minutes * fraction)

        session_days = defaultdict(set)
        cycle_progress = defaultdict(lambda: defaultdict(list))
        session_ids = {target.id for target in source.study_targets if uses_sessions(target)}
        if session_ids:
            recorded_ids = set()
            for item, result in self._study_result_repository.list_recorded_items(participant_id=participant_id):
                recorded_ids.add(item.id)
                if item.study_target_id not in session_ids or result.status == StudyResultStatus.NOT_DONE:
                    continue
                day = item.study_date if item.start_at is None else to_jst(item.start_at).date()
                if day <= to_jst(reference_time).date():
                    if result.status == StudyResultStatus.COMPLETED or result.actual_end_position is not None:
                        session_days[item.study_target_id].add(day)
                    if item.study_cycle is not None and item.range_start is not None:
                        end = result.actual_end_position
                        if end is None and result.status == StudyResultStatus.COMPLETED:
                            end = item.range_end
                        if end is not None:
                            cycle_progress[item.study_target_id][item.study_cycle].append((item.range_start, end))
            for item in fixed_plan_items:
                if item.study_target_id in session_ids:
                    session_days[item.study_target_id].add(to_jst(item.start_at).date())
            if operation_type == PlanOperationType.REPLAN_TOMORROW:
                retained = self._resolve_plan_at(participant_id=participant_id, at=reference_time)
                if retained is not None:
                    today = to_jst(reference_time).date()
                    for item in self._plan_repository.list_items(participant_id=participant_id, plan_id=retained.id):
                        if item.study_target_id not in session_ids or item.is_cancelled or item.id in recorded_ids:
                            continue
                        day = item.study_date if item.start_at is None else to_jst(item.start_at).date()
                        if day == today:
                            session_days[item.study_target_id].add(day)

        return _PreparedContext(
            source=source,
            snapshot=snapshot,
            reference_time=reference_time,
            effective_from=(
                effective_from
            ),
            horizon_end=(
                horizon_end
            ),
            carried_items=(
                carried_items
            ),
            fixed_plan_items=(
                fixed_plan_items
            ),
            free_slots=(
                free_slots
            ),
            work_segments=(
                work_segments
            ),
            studied_today_minutes=studied_today_minutes,
            session_days=session_days,
            cycle_progress=cycle_progress,
            elapsed_first_day=elapsed_first_day,
        )

    def _load_source_data(
        self,
        participant_id: str,
    ) -> _SourceData:

        time_settings = ParticipantRepository(
            self._db_path
        ).get_time_settings(participant_id)


        # アーカイブされていない学習タスクのみ取得
        study_targets = tuple(
            self._study_target_repository
            .list_active_by_participant(
                participant_id
            )
        )

        if any(target.kind == StudyTargetKind.MATERIAL and (
            target.estimated_minutes_per_unit is None or not math.isfinite(target.estimated_minutes_per_unit)
            or target.estimated_minutes_per_unit <= 0) for target in study_targets):
            raise SourceDataIncompleteError("Material estimate must be positive and finite")

        active_target_ids = {
            target.id
            for target in study_targets
        }

        # Goalも有効なものだけ取得
        goals = tuple(
            self._goal_repository
            .list_active_by_participant(
                participant_id
            )
        )

        # LearningPolicyにarchived_atはない。
        # 有効なStudyTargetに対応するものだけ使用する。
        policies_by_target = {
            policy.study_target_id: policy
            for policy in (
                self._learning_policy_repository
                .list_by_participant(
                    participant_id
                )
            )
            if policy.study_target_id in active_target_ids
        }

        learning_policies = tuple(
            (
                policies_by_target[target.id]
                if target.id in policies_by_target
                else LearningPolicy.default_for_target(
                    target
                )
            )
            for target in study_targets
        )

        weekly_available_times = tuple(
            self
            ._availability_repository
            .list_available_times(
                participant_id
            )
        )

        busy_events = tuple(
            self
            ._availability_repository
            .list_busy_events(
                participant_id
            )
        )

        extra_available_times = tuple(
            self
            ._availability_repository
            .list_extra_available_times(
                participant_id
            )
        )

        all_theme_completed = (
            self._study_result_repository
            .sum_theme_actual_minutes_by_target(
                participant_id=participant_id
            )
        )

        theme_completed = {
            target_id: minutes
            for target_id, minutes in all_theme_completed.items()
            if target_id in active_target_ids
        }

        invalid_goal_ids = [
            goal.id
            for goal in goals
            if goal.study_target_id not in active_target_ids
        ]

        if invalid_goal_ids:
            raise SourceDataIncompleteError(
                "Active Goals reference inactive StudyTargets: "
                f"{invalid_goal_ids}"
            )

        return _SourceData(
            study_targets=(
                study_targets
            ),
            time_mode=(
                time_settings.mode
                if time_settings is not None
                else None
            ),
            daily_target_minutes=(
                time_settings.daily_target_minutes
                if time_settings is not None
                else None
            ),
            weekend_target_minutes=(
                time_settings.weekend_target_minutes
                if time_settings is not None
                else None
            ),
            goals=goals,
            learning_policies=(
                learning_policies
            ),
            weekly_available_times=(
                weekly_available_times
            ),
            busy_events=(
                busy_events
            ),
            extra_available_times=(
                extra_available_times
            ),
            theme_completed_minutes_by_target=(
                theme_completed
            ),
        )

    # =====================================================
    # Feasibility
    # =====================================================

    def _analyze_feasibility(
        self,
        *,
        prepared: _PreparedContext,
        strict_goal_ids: set[int],
    ) -> FeasibilityResult:
        source = prepared.source
        direct_goals = [
            Goal(
                id=-target.id, participant_id=target.participant_id,
                study_target_id=target.id, goal_type=GoalType.ASSIGNMENT,
                title=target.title, importance=Importance.HIGH,
                deadline_at=datetime.combine(target.deadline_date + timedelta(days=1), time.min, JST),
                deadline_is_date_only=True,
                ranges=[GoalRange(r.start_position, r.end_position) for r in target.ranges],
            )
            for target in source.study_targets
            if target.kind == StudyTargetKind.MATERIAL and target.deadline_date is not None and not uses_sessions(target)
        ]
        goals = (*source.goals, *direct_goals)
        segments = (
            self._work_segment_builder.build(
                study_targets=[target for target in source.study_targets if not uses_sessions(target)], goals=goals,
                theme_completed_minutes_by_target=source.theme_completed_minutes_by_target,
            ) if direct_goals else prepared.work_segments
        )

        # Fixed material work consumes its slot, but work already assigned to a
        # fixed slot before the corresponding deadline does not need another one.
        goal_deadlines = {goal.id: goal.deadline_at for goal in goals}
        for item in prepared.carried_items:
            if item.range_start is None or item.range_end is None:
                continue
            remaining = []
            for segment in segments:
                if segment.study_target_id != item.study_target_id or segment.kind != StudyTargetKind.MATERIAL:
                    remaining.append(segment)
                    continue
                first = max(segment.range_start, item.range_start)
                last = min(segment.range_end, item.range_end)
                satisfied = {g for g in segment.required_by_goal_ids if item.end_at <= goal_deadlines[g]}
                if first > last or not satisfied:
                    remaining.append(segment)
                    continue
                unit_minutes = segment.estimated_minutes / segment.material_unit_count
                for start, end, remove in (
                    (segment.range_start, first - 1, set()),
                    (first, last, satisfied),
                    (last + 1, segment.range_end, set()),
                ):
                    if start <= end:
                        remaining.append(replace(
                            segment, range_start=start, range_end=end,
                            estimated_minutes=(end - start + 1) * unit_minutes,
                            required_by_goal_ids=tuple(g for g in segment.required_by_goal_ids if g not in remove),
                            direct_goal_ids=tuple(g for g in segment.direct_goal_ids if g not in remove),
                        ))
            segments = remaining

        def analyze(ids: set[int]) -> FeasibilityResult:
            return self._feasibility_analyzer.analyze(
                effective_from=prepared.effective_from, goals=goals,
                work_segments=segments,
                weekly_available_times=source.weekly_available_times,
                extra_available_times=source.extra_available_times,
                busy_events=source.busy_events,
                fixed_plan_items=prepared.fixed_plan_items,
                strict_goal_ids=ids,
            )

        direct_ids = {goal.id for goal in direct_goals}
        if direct_ids:
            direct_only = analyze(direct_ids)
            if not direct_only.strict_set_feasible:
                raise SchedulingFailedError(
                    " ".join(self._deadline_warnings(direct_only, prepared.effective_from))
                    + " 期限・学習量・勉強できる時間を見直してください。"
                )
        result = analyze(strict_goal_ids | direct_ids)
        return replace(result, goal_results=tuple(g for g in result.goal_results if g.goal_id not in direct_ids))

    # =====================================================
    # Replan / carry-forward
    # =====================================================

    def _collect_carry_forward(
        self,
        *,
        participant_id: str,
        operation_type: PlanOperationType,
        source: _SourceData,
        reference_time: datetime,
        effective_from: datetime,
        horizon_end: datetime,
    ) -> tuple[
        CarryForwardPlanItem,
        ...,
    ]:

        if (
            operation_type
            == PlanOperationType.INITIAL
        ):
            return ()

        source_plan = (
            self._resolve_plan_at(
                participant_id=(
                    participant_id
                ),
                at=effective_from,
            )
        )

        if source_plan is None:
            return ()

        plan_items = (
            self
            ._plan_repository
            .list_items(
                participant_id=(
                    participant_id
                ),
                plan_id=(
                    source_plan.id
                ),
            )
        )

        # 今後の計画に含めるStudyTargetのID
        active_target_ids = {
            target.id
            for target in source.study_targets
        }

        # アーカイブ済みStudyTargetの予定は引き継がない
        moved_sources = scheduled_remainder_sources(plan_items)
        active_plan_items = [
            item
            for item in plan_items
            if item.study_target_id in active_target_ids and item.id not in moved_sources
        ]

        if source_plan.time_mode != PlanningTimeMode.DETAILED:
            effective_date = to_jst(effective_from).date()
            uncarryable_items = [
                item
                for item in active_plan_items
                if item.origin == PlanItemOrigin.USER_MODIFIED
                and not item.is_cancelled
                and item.study_date is not None
                and item.study_date >= effective_date
                and self._study_result_repository.get_by_plan_item(
                    participant_id=participant_id,
                    plan_item_id=item.id,
                )
                is None
            ]
            if uncarryable_items:
                raise UserModifiedConflictError(
                    "日別計画の手動調整済み未完了項目をこの形式では安全に引き継げません。"
                    "変更した予定を見直してから、計画を作り直してください。"
                )

        return (
            self
            ._replan_rules
            .collect_carry_forward(
                plan_items=(
                    active_plan_items
                ),
                study_targets=list(
                    source.study_targets
                ),
                now=reference_time,
                effective_from=(
                    effective_from
                ),
                horizon_end=(
                    horizon_end
                ),
            )
        )

    def _resolve_plan_at(
        self,
        *,
        participant_id: str,
        at: datetime,
    ) -> Plan | None:

        plans = (
            self
            ._plan_repository
            .list_by_participant(
                participant_id,
                include_cleared=False,
            )
        )

        candidates = [
            plan
            for plan in plans
            if plan.effective_from <= at
        ]

        if not candidates:
            return None

        selected = max(
            candidates,
            key=lambda plan: (
                plan.version_no
            ),
        )

        # expired selected Planから
        # older Planへfallbackしない。
        if at >= selected.horizon_end:
            return None

        return selected

    @staticmethod
    def _horizon_end(
        effective_from: datetime,
    ) -> datetime:

        local = to_jst(
            effective_from
        )

        return datetime.combine(
            local.date()
            + timedelta(
                days=7
            ),
            time.min,
            tzinfo=JST,
        )

    # =====================================================
    # AI② + optional Scheduler
    # =====================================================

    def _reserved_chunks_from_carry_forward(
        self,
        *,
        carried_items: Sequence[
            CarryForwardPlanItem
        ],
        study_targets: Sequence[
            StudyTarget
        ],
        theme_completed_minutes_by_target: Mapping[
            int,
            int,
        ],
    ) -> tuple[
        WorkChunk,
        ...,
    ]:

        targets_by_id = {
            target.id: target
            for target
            in study_targets
        }

        theme_offsets = dict(
            theme_completed_minutes_by_target
        )

        result: list[
            WorkChunk
        ] = []

        ordered = sorted(
            carried_items,
            key=lambda item: (
                item.start_at,
                item.end_at,
                item
                .source_plan_item_id,
            ),
        )

        for sequence_no, item in enumerate(
            ordered
        ):
            target = targets_by_id[
                item.study_target_id
            ]

            theme_start = None
            theme_end = None

            if (
                target.kind
                == StudyTargetKind.THEME
            ):
                theme_start = (
                    theme_offsets.get(
                        target.id,
                        0,
                    )
                )

                theme_end = (
                    theme_start
                    + item.planned_minutes - item.review_minutes
                )

                theme_offsets[
                    target.id
                ] = theme_end

            result.append(
                WorkChunk(
                    chunk_id=(
                        f"{item.study_target_id}:"
                        "RESERVED:"
                        f"{item.source_plan_item_id}"
                    ),
                    study_target_id=(
                        item.study_target_id
                    ),
                    kind=target.kind,
                    estimated_minutes=float(
                        item.planned_minutes - item.review_minutes
                    ),
                    scheduled_duration_minutes=(
                        item.planned_minutes
                    ),
                    sequence_no=(
                        sequence_no
                    ),
                    mandatory=True,
                    required_by_goal_ids=(),
                    must_finish_before=None,
                    not_before=(
                        item.start_at
                    ),
                    planning_priority_rank=None,
                    range_start=(
                        item.range_start
                    ),
                    range_end=(
                        item.range_end
                    ),
                    theme_minute_start=(
                        theme_start
                    ),
                    theme_minute_end=(
                        theme_end
                    ),
                )
            )

        return tuple(
            result
        )

    def _subtract_reserved_material_work(
        self,
        *,
        chunks: Sequence[
            WorkChunk
        ],
        carried_items: Sequence[
            CarryForwardPlanItem
        ],
        study_targets: Sequence[
            StudyTarget
        ],
    ) -> list[
        WorkChunk
    ]:

        targets_by_id = {
            target.id: target
            for target
            in study_targets
        }

        reserved_by_target: dict[
            int,
            list[
                CarryForwardPlanItem
            ],
        ] = {}

        for item in carried_items:
            if (
                item.range_start
                is None
                or item.range_end
                is None
            ):
                continue

            reserved_by_target.setdefault(
                item.study_target_id,
                [],
            ).append(
                item
            )

        result: list[
            WorkChunk
        ] = []

        for chunk in chunks:
            if (
                chunk.kind
                != StudyTargetKind.MATERIAL
            ):
                result.append(
                    chunk
                )

                continue

            if (
                chunk.range_start is None
                or chunk.range_end is None
            ):
                raise DomainValidationError(
                    "mandatory Material "
                    "WorkChunk requires range"
                )

            intervals = [
                (
                    chunk.range_start,
                    chunk.range_end,
                )
            ]

            for reserved in (
                reserved_by_target.get(
                    chunk.study_target_id,
                    [],
                )
            ):
                assert (
                    reserved.range_start
                    is not None
                )

                assert (
                    reserved.range_end
                    is not None
                )

                intervals = (
                    self
                    ._subtract_interval_list(
                        intervals=(
                            intervals
                        ),
                        remove_start=(
                            reserved
                            .range_start
                        ),
                        remove_end=(
                            reserved
                            .range_end
                        ),
                    )
                )

            target = targets_by_id[
                chunk.study_target_id
            ]

            unit_minutes = (
                target
                .estimated_minutes_per_unit
            )

            if (
                unit_minutes is None
                or unit_minutes <= 0
            ):
                raise (
                    SourceDataIncompleteError(
                        "Material StudyTarget "
                        "requires "
                        "estimated_minutes_per_unit"
                    )
                )

            for index, (
                start,
                end,
            ) in enumerate(
                intervals
            ):
                estimated = (
                    (
                        end
                        - start
                        + 1
                    )
                    * unit_minutes
                )

                result.append(
                    replace(
                        chunk,
                        chunk_id=(
                            f"{chunk.chunk_id}:"
                            f"R{index}"
                        ),
                        estimated_minutes=(
                            estimated
                        ),
                        scheduled_duration_minutes=(
                            scheduled_duration_minutes(
                                estimated
                            )
                        ),
                        range_start=(
                            start
                        ),
                        range_end=(
                            end
                        ),
                    )
                )

        return (
            self
            ._resequence_material_chunks(result, study_targets)
        )

    @staticmethod
    def _subtract_interval_list(
        *,
        intervals: Sequence[
            tuple[
                int,
                int,
            ]
        ],
        remove_start: int,
        remove_end: int,
    ) -> list[
        tuple[
            int,
            int,
        ]
    ]:

        result: list[
            tuple[
                int,
                int,
            ]
        ] = []

        for start, end in intervals:
            if (
                remove_end < start
                or remove_start > end
            ):
                result.append(
                    (
                        start,
                        end,
                    )
                )

                continue

            if start < remove_start:
                result.append(
                    (
                        start,
                        remove_start - 1,
                    )
                )

            if remove_end < end:
                result.append(
                    (
                        remove_end + 1,
                        end,
                    )
                )

        return result

    @staticmethod
    def _material_positions(study_targets: Sequence[StudyTarget]) -> dict[int, dict[int, int]]:
        return {target.id: {position: index for index, position in enumerate(
            WorkSegmentBuilder._build_material_path(target))}
            for target in study_targets if target.kind == StudyTargetKind.MATERIAL}

    @staticmethod
    def _resequence_material_chunks(chunks: Sequence[WorkChunk], study_targets: Sequence[StudyTarget]) -> list[WorkChunk]:
        positions = PlanGenerationPipelineService._material_positions(study_targets)
        material_by_target: dict[int, list[WorkChunk]] = {}
        result = []
        for chunk in chunks:
            if chunk.kind == StudyTargetKind.MATERIAL:
                material_by_target.setdefault(chunk.study_target_id, []).append(chunk)
            else:
                result.append(chunk)
        for target_id, target_chunks in material_by_target.items():
            ordered = sorted(target_chunks, key=lambda chunk: (positions[target_id][chunk.range_start], chunk.chunk_id))
            result.extend(replace(chunk, sequence_no=index) for index, chunk in enumerate(ordered))
        return result

    def _apply_reserved_precedence(
        self,
        *,
        study_targets: Sequence[StudyTarget],
        chunks: Sequence[
            WorkChunk
        ],
        carried_items: Sequence[
            CarryForwardPlanItem
        ],
    ) -> list[
        WorkChunk
    ]:
        """
        Material USER_MODIFIEDを
        precedence barrierとして扱う。

        例:
        current p.10
        fixed p.20-25 at 18:00

        p.10-19
        -> must_finish_before = 18:00

        p.26+
        -> not_before = fixed end
        """

        positions = self._material_positions(study_targets)
        reserved_by_target: dict[
            int,
            list[
                CarryForwardPlanItem
            ],
        ] = {}

        for item in carried_items:
            if (
                item.range_start
                is None
                or item.range_end
                is None
            ):
                continue

            reserved_by_target.setdefault(
                item.study_target_id,
                [],
            ).append(
                item
            )

        for target_id, values in reserved_by_target.items():
            values.sort(key=lambda item: positions[target_id][item.range_start])

        result: list[
            WorkChunk
        ] = []

        for chunk in chunks:
            if (
                chunk.kind
                != StudyTargetKind.MATERIAL
                or chunk.range_start
                is None
                or chunk.range_end
                is None
            ):
                result.append(
                    chunk
                )

                continue

            previous_reserved = None
            next_reserved = None

            for reserved in (
                reserved_by_target.get(
                    chunk.study_target_id,
                    [],
                )
            ):
                assert (
                    reserved.range_start
                    is not None
                )

                assert (
                    reserved.range_end
                    is not None
                )

                if (
                    positions[chunk.study_target_id][reserved.range_end]
                    < positions[chunk.study_target_id][chunk.range_start]
                ):
                    previous_reserved = (
                        reserved
                    )

                    continue

                if (
                    positions[chunk.study_target_id][reserved.range_start]
                    > positions[chunk.study_target_id][chunk.range_end]
                ):
                    next_reserved = (
                        reserved
                    )

                    break

            not_before = (
                chunk.not_before
            )

            if (
                previous_reserved
                is not None
            ):
                if (
                    not_before is None
                    or (
                        previous_reserved
                        .end_at
                        > not_before
                    )
                ):
                    not_before = (
                        previous_reserved
                        .end_at
                    )

            must_finish_before = (
                chunk
                .must_finish_before
            )

            if next_reserved is not None:
                if (
                    must_finish_before
                    is None
                    or (
                        next_reserved
                        .start_at
                        < must_finish_before
                    )
                ):
                    must_finish_before = (
                        next_reserved
                        .start_at
                    )

            if (
                not_before is not None
                and (
                    must_finish_before
                    is not None
                )
                and (
                    not_before
                    >= must_finish_before
                )
            ):
                raise (
                    UserModifiedConflictError(
                        "reserved Material work "
                        "creates an impossible "
                        "precedence window"
                    )
                )

            result.append(
                replace(
                    chunk,
                    not_before=(
                        not_before
                    ),
                    must_finish_before=(
                        must_finish_before
                    ),
                )
            )

        return result

    # =====================================================
    # Helpers
    # =====================================================


    def _safe_fail_attempt(
        self,
        *,
        participant_id: str,
        attempt_id: int,
        error_type: str,
        now: datetime,
    ) -> None:

        try:
            (
                self
                ._attempt_service
                .fail(
                    participant_id=(
                        participant_id
                    ),
                    attempt_id=(
                        attempt_id
                    ),
                    error_type=(
                        error_type
                    ),
                    now=now,
                )
            )

        except (
            AttemptNotActiveError
        ):
            # ABANDONED / FAILED /
            # SUCCEEDEDを上書きしない。
            pass

    def _safe_fail_ai_interaction(
        self,
        *,
        participant_id: str,
        interaction_id: int,
        error_type: str,
    ) -> None:

        try:
            (
                self
                ._ai_interaction_repository
                .mark_failed(
                    participant_id=(
                        participant_id
                    ),
                    interaction_id=(
                        interaction_id
                    ),
                    error_type=(
                        error_type
                    ),
                )
            )

        except RuntimeError:
            pass

    @staticmethod
    def _error_type(
        exc: Exception,
    ) -> str:
        if isinstance(exc, AIConfigurationError):
            return "AI_CONFIGURATION"
        if isinstance(exc, AIRequestTimeoutError):
            return "AI_TIMEOUT"
        if isinstance(exc, AIPlacementInvalidError):
            return "AI_PLACEMENT_INVALID"

        if isinstance(
            exc,
            SchedulingFailedError,
        ):
            return (
                ERROR_SCHEDULING_FAILED
            )

        if isinstance(
            exc,
            SourceDataIncompleteError,
        ):
            return (
                ERROR_SOURCE_DATA_INCOMPLETE
            )

        if isinstance(
            exc,
            UserModifiedConflictError,
        ):
            return (
                ERROR_USER_MODIFIED_CONFLICT
            )

        if isinstance(
            exc,
            PlanningDataChangedError,
        ):
            return (
                "PLANNING_DATA_CHANGED"
            )

        if isinstance(
            exc,
            PlanValidationFailedError,
        ):
            return (
                "PLAN_VALIDATION_FAILED"
            )

        if isinstance(
            exc,
            AIOutputInvalidError,
        ):
            return (
                ERROR_AI_OUTPUT_INVALID
            )

        if isinstance(
            exc,
            AIGenerationError,
        ):
            return (
                ERROR_AI_FAILED
            )

        return (
            "PLAN_GENERATION_FAILED"
        )

    def _build_learning_policy_minimum_chunks(
        self,
        *,
        study_targets: Sequence[StudyTarget],
        learning_policies: Sequence[LearningPolicy],
        theme_completed_minutes_by_target: Mapping[int, int],
        effective_from: datetime,
        horizon_end: datetime,
        existing_mandatory_chunks: Sequence[WorkChunk],
        goals: Sequence[Goal] = (),
    ) -> list[WorkChunk]:
        """LearningPolicyの最低条件をPython側のHard workとして構築する。"""
        ensure_aware(effective_from)
        ensure_aware(horizon_end)

        policies_by_target = {
            policy.study_target_id: policy
            for policy in learning_policies
        }

        existing_material_positions: dict[int, set[int]] = {}
        existing_theme_ends: dict[int, int] = {}
        for chunk in existing_mandatory_chunks:
            if chunk.kind == StudyTargetKind.MATERIAL:
                if chunk.range_start is not None and chunk.range_end is not None:
                    existing_material_positions.setdefault(chunk.study_target_id, set()).update(range(chunk.range_start, chunk.range_end+1))
            elif (
                chunk.kind == StudyTargetKind.THEME
                and chunk.theme_minute_end is not None
            ):
                existing_theme_ends[chunk.study_target_id] = max(
                    existing_theme_ends.get(chunk.study_target_id, 0),
                    chunk.theme_minute_end,
                )

        result: list[WorkChunk] = []
        for target in sorted(study_targets, key=lambda item: item.id):
            policy = policies_by_target.get(target.id)
            if policy is None:
                continue
            if policy.minimum_sessions_per_week <= 0 or policy.minimum_minutes <= 0:
                continue

            session_count = min(7, policy.minimum_sessions_per_week)
            session_minutes = max(
                10,
                ((policy.minimum_minutes + 4) // 5) * 5,
            )

            if target.kind == StudyTargetKind.MATERIAL:
                estimate = target.estimated_minutes_per_unit
                if target.next_position is None or target.ranges is None or estimate is None or estimate <= 0:
                    continue

                path: list[int] = []
                for target_range in sorted(target.ranges, key=lambda item: item.sequence_no):
                    path.extend(range(
                        target_range.start_position,
                        target_range.end_position + 1,
                    ))
                try:
                    cursor = path.index(target.next_position)
                except ValueError:
                    continue

                remaining = [position for position in path[cursor:]
                             if position not in existing_material_positions.get(target.id, set())
                             and not target.has_confirmed_position(position)]
                units_used = 0
                for session_index in range(session_count):
                    unit_count = min(len(remaining) - units_used, max(1, math.ceil(session_minutes / estimate)))
                    if unit_count <= 0:
                        break
                    selected = remaining[units_used:units_used + unit_count]
                    blocks = []
                    for position in selected:
                        if blocks and blocks[-1][-1] + 1 == position:
                            blocks[-1].append(position)
                        else:
                            blocks.append([position])
                    for index, block in enumerate(blocks):
                        actual_estimate = len(block) * float(estimate)
                        actual_duration = scheduled_duration_minutes(actual_estimate)
                        if len(blocks) == 1:
                            actual_duration = max(actual_duration, session_minutes)
                        result.append(WorkChunk(chunk_id=f"{target.id}:POLICY:{session_index + 1}:{index}",
                            study_target_id=target.id, kind=StudyTargetKind.MATERIAL, estimated_minutes=actual_estimate,
                            scheduled_duration_minutes=actual_duration, sequence_no=1000 + session_index,
                            mandatory=True, required_by_goal_ids=(), not_before=effective_from,
                            must_finish_before=horizon_end, range_start=block[0], range_end=block[-1]))
                    units_used += unit_count

            elif target.kind == StudyTargetKind.THEME:
                completed = theme_completed_minutes_by_target.get(target.id, 0)
                remaining = theme_remaining_minutes(target, goals, completed)
                start = max(completed, existing_theme_ends.get(target.id, 0))
                for session_index in range(session_count):
                    amount = session_minutes if remaining is None else min(session_minutes, completed + remaining - start)
                    if amount <= 0:
                        break
                    end = start + amount
                    result.append(
                        WorkChunk(
                            chunk_id=f"{target.id}:POLICY:{session_index + 1}",
                            study_target_id=target.id,
                            kind=StudyTargetKind.THEME,
                            estimated_minutes=float(amount),
                            scheduled_duration_minutes=scheduled_duration_minutes(amount),
                            sequence_no=1000 + session_index,
                            mandatory=True,
                            required_by_goal_ids=(),
                            not_before=effective_from,
                            must_finish_before=horizon_end,
                            theme_minute_start=start,
                            theme_minute_end=end,
                        )
                    )
                    start = end

        return result

    def _schedule_mandatory_with_repair(
        self,
        *,
        chunks: Sequence[
            WorkChunk
        ],
        free_slots: Sequence[
            FreeSlot
        ],
        study_targets: Sequence[
            StudyTarget
        ],
    ) -> tuple[
        list[
            WorkChunk
        ],
        ScheduleResult,
    ]:
        """
        Mandatory WorkChunkのdeterministic repair。

        優先順位:

        1. 通常greedy
        distributed practiceあり

        2. WorkChunk split

        3. split後も失敗したら
        distributed practiceを弱め、
        同日複数sessionを許可

        Hard constraints:
        - deadline
        - not_before
        - Material ordering
        - FreeSlot

        は常に維持する。
        """

        targets_by_id = {
            target.id: target
            for target
            in study_targets
        }

        current_chunks = list(
            chunks
        )

        # ==========================================
        # STEP 1
        # standard greedy
        # ==========================================

        schedule = (
            self._scheduler.schedule(
                chunks=current_chunks,
                free_slots=free_slots,
                prefer_distributed_practice=True,
            )
        )

        if schedule.success:
            return (
                current_chunks,
                schedule,
            )

        # ==========================================
        # STEP 2
        # deterministic split repair
        # ==========================================

        for _round in range(6):
            repaired: list[
                WorkChunk
            ] = []

            changed = False

            for chunk in current_chunks:
                target = (
                    targets_by_id.get(
                        chunk.study_target_id
                    )
                )

                if target is None:
                    raise (
                        SourceDataIncompleteError(
                            "WorkChunk references "
                            "unknown StudyTarget: "
                            f"{chunk.study_target_id}"
                        )
                    )

                split_chunks = (
                    self
                    ._split_mandatory_chunk_once(
                        chunk=chunk,
                        target=target,
                    )
                )

                if len(split_chunks) > 1:
                    changed = True

                repaired.extend(
                    split_chunks
                )

            if not changed:
                break

            current_chunks = (
                self
                ._resequence_material_chunks(repaired, study_targets)
            )

            # --------------------------------------
            # 2-A
            # distributed practiceあり
            # --------------------------------------

            schedule = (
                self._scheduler.schedule(
                    chunks=current_chunks,
                    free_slots=free_slots,
                    prefer_distributed_practice=True,
                )
            )

            if schedule.success:
                return (
                    current_chunks,
                    schedule,
                )

            # --------------------------------------
            # 2-B
            # 同日複数sessionを積極的に許可
            #
            # Hard constraintではない
            # distributed practiceを外す。
            # --------------------------------------

            schedule = (
                self._scheduler.schedule(
                    chunks=current_chunks,
                    free_slots=free_slots,
                    prefer_distributed_practice=False,
                )
            )

            if schedule.success:
                return (
                    current_chunks,
                    schedule,
                )

        # ==========================================
        # STEP 3
        # split不能になった後も最後に
        # compact schedulingを試す
        # ==========================================

        schedule = (
            self._scheduler.schedule(
                chunks=current_chunks,
                free_slots=free_slots,
                prefer_distributed_practice=False,
            )
        )

        return (
            current_chunks,
            schedule,
        )

    def _split_mandatory_chunk_once(
        self,
        *,
        chunk: WorkChunk,
        target: StudyTarget,
    ) -> list[
        WorkChunk
    ]:
        """
        Mandatory WorkChunkを
        deterministicに1段階splitする。

        現時点ではMaterialを対象とする。

        Materialでは、
        rangeをordered sequence上で
        前半/後半へ分割する。

        splitによってcalendar minutesが
        増えてしまう場合はsplitしない。
        """

        if (
            chunk.kind
            != StudyTargetKind.MATERIAL
        ):
            return [
                chunk
            ]

        if (
            chunk.range_start is None
            or chunk.range_end is None
        ):
            raise DomainValidationError(
                "Material WorkChunk "
                "requires range"
            )

        if (
            target.kind
            != StudyTargetKind.MATERIAL
        ):
            raise DomainValidationError(
                "Material WorkChunk target "
                "must be MATERIAL"
            )

        unit_minutes = (
            target
            .estimated_minutes_per_unit
        )

        if (
            unit_minutes is None
            or unit_minutes <= 0
        ):
            raise (
                SourceDataIncompleteError(
                    "Material StudyTarget "
                    "requires positive "
                    "estimated_minutes_per_unit"
                )
            )

        unit_count = (
            chunk.range_end
            - chunk.range_start
            + 1
        )

        # 1 unitならsplit不能。
        if unit_count <= 1:
            return [
                chunk
            ]

        left_unit_count = (
            unit_count // 2
        )

        right_unit_count = (
            unit_count
            - left_unit_count
        )

        if (
            left_unit_count <= 0
            or right_unit_count <= 0
        ):
            return [
                chunk
            ]

        left_start = (
            chunk.range_start
        )

        left_end = (
            left_start
            + left_unit_count
            - 1
        )

        right_start = (
            left_end + 1
        )

        right_end = (
            chunk.range_end
        )

        left_estimated = (
            left_unit_count
            * unit_minutes
        )

        right_estimated = (
            right_unit_count
            * unit_minutes
        )

        left_scheduled = (
            scheduled_duration_minutes(
                left_estimated
            )
        )

        right_scheduled = (
            scheduled_duration_minutes(
                right_estimated
            )
        )

        # splitによってcalendar capacityが
        # 増えるなら、むやみに細分化しない。
        #
        # 例:
        # original 10分
        # ↓
        # 10分 + 10分
        #
        # はcapacityを倍消費するので禁止。
        if (
            left_scheduled
            + right_scheduled
            > chunk
            .scheduled_duration_minutes
        ):
            return [
                chunk
            ]

        left = replace(
            chunk,
            chunk_id=(
                f"{chunk.chunk_id}:S0"
            ),
            estimated_minutes=(
                left_estimated
            ),
            scheduled_duration_minutes=(
                left_scheduled
            ),
            range_start=(
                left_start
            ),
            range_end=(
                left_end
            ),
        )

        right = replace(
            chunk,
            chunk_id=(
                f"{chunk.chunk_id}:S1"
            ),
            estimated_minutes=(
                right_estimated
            ),
            scheduled_duration_minutes=(
                right_scheduled
            ),
            range_start=(
                right_start
            ),
            range_end=(
                right_end
            ),
        )

        return [
            left,
            right,
        ]
