from __future__ import annotations

from datetime import datetime
from collections.abc import Callable
from pathlib import Path
from typing import Mapping

from domain.enums import (
    GoalMode,
    PlanOperationType,
)
from domain.time_rules import (
    ensure_aware,
)
from repositories.goal_repository import GoalRepository
from repositories.plan_generation_attempt_repository import (
    PlanGenerationAttemptRepository,
)
from services.plan_generation_logging import (
    get_plan_generation_logger,
)


class PlanGenerationApplicationService:
    """
    Streamlitから見えるPlan生成の唯一の入口。

    UIはFreeSlotBuilder / Scheduler /
    AttemptRepository等を直接呼ばない。
    """

    def __init__(
        self,
        *,
        db_path: str | Path,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db_path = Path(
            db_path
        )
        self._clock = clock

        self._logger = (
            get_plan_generation_logger(
                self._db_path
            )
        )

    def preview(
        self, *, participant_id: str, operation_type: PlanOperationType,
        now: datetime, started_at: datetime | None = None,
    ):
        from services.plan_generation_pipeline_service import (
            PlanGenerationPipelineService,
        )

        return PlanGenerationPipelineService(db_path=self._db_path).preview(
            participant_id=participant_id, operation_type=operation_type, now=now, started_at=started_at
        )

    def generate(
        self,
        *,
        participant_id: str,
        operation_type: PlanOperationType,
        now: datetime,
        expected_state: tuple[int, int] | None = None,
    ):
        ensure_aware(
            now
        )

        self._logger.info(
            "plan_generation_started "
            "operation_type=%s",
            operation_type.value,
        )

        try:
            result = self._generate_impl(
                participant_id=(
                    participant_id
                ),
                operation_type=(
                    operation_type
                ),
                now=now,
                expected_state=expected_state,
            )
        except Exception as exc:
            self._logger.error("plan_generation_failed operation_type=%s error_type=%s",
                operation_type.value, type(exc).__name__)
            raise

        if result.succeeded:
            plan = result.plan
            self._logger.info(
                "plan_created "
                "operation_type=%s "
                "attempt_id=%s plan_id=%s version_no=%s "
                "effective_from=%s horizon_end=%s",
                operation_type.value,
                result.attempt_id,
                plan.id if plan is not None else None,
                plan.version_no if plan is not None else None,
                plan.effective_from.isoformat()
                if plan is not None
                else None,
                plan.horizon_end.isoformat()
                if plan is not None
                else None,
            )
        elif result.awaiting_goal_decision:
            self._logger.info(
                "plan_generation_waiting_for_goal_decision "
                "operation_type=%s "
                "attempt_id=%s",
                operation_type.value,
                result.attempt_id,
            )
        else:
            self._logger.warning(
                "plan_generation_finished_without_plan "
                "operation_type=%s "
                "attempt_id=%s stage=%s",
                operation_type.value,
                result.attempt_id,
                result.stage.value,
            )

        return result

    def _generate_impl(
        self,
        *,
        participant_id: str,
        operation_type: PlanOperationType,
        now: datetime,
        expected_state: tuple[int, int] | None = None,
    ):
        """
        ここには10/12までに作成した
        Plan generation pipeline本体を接続する。

        UIからこの下の構成要素を
        直接呼び出してはいけない。

        すでに別Serviceにpipeline本体がある場合は、
        このメソッドをそのServiceへのdelegateにする。
        """

        from services.plan_generation_pipeline_service import (
            PlanGenerationPipelineService,
        )

        pipeline = (
            PlanGenerationPipelineService(
                db_path=self._db_path, clock=self._clock,
            )
        )

        return pipeline.generate(
            participant_id=(
                participant_id
            ),
            operation_type=(
                operation_type
            ),
            now=now,
            expected_state=expected_state,
        )

    def get_active_attempt(
        self,
        *,
        participant_id: str,
    ):
        """現在進行中のPlan生成Attemptを取得する。"""
        repository = PlanGenerationAttemptRepository(
            self._db_path
        )
        return repository.get_current_in_progress(
            participant_id
        )

    def discard_outdated_decision(self, *, participant_id: str, now: datetime) -> bool:
        return PlanGenerationAttemptRepository(self._db_path).discard_outdated_decision(
            participant_id=participant_id, now=now,
        )

    def list_goals_for_decision(
        self,
        *,
        participant_id: str,
    ):
        """ユーザーが保証レベルを選択するGoal一覧。"""
        repository = GoalRepository(
            self._db_path
        )
        return repository.list_active_by_participant(
            participant_id
        )

    def continue_after_goal_decision(
        self,
        *,
        participant_id: str,
        attempt_id: int,
        goal_modes: Mapping[int, GoalMode],
        now: datetime,
    ):
        """既存Attemptから計画生成を再開する。"""
        ensure_aware(now)

        from services.plan_generation_pipeline_service import (
            PlanGenerationPipelineService,
        )

        pipeline = PlanGenerationPipelineService(
            db_path=self._db_path, clock=self._clock,
        )

        try:
            return pipeline.continue_after_goal_decision(
                participant_id=participant_id,
                attempt_id=attempt_id,
                goal_modes=goal_modes,
                now=now,
            )
        except Exception as exc:
            self._logger.error("plan_generation_resume_failed attempt_id=%s error_type=%s",
                attempt_id, type(exc).__name__)
            raise

    def resume_scheduling(self, *, participant_id: str, attempt_id: int, now: datetime):
        from services.plan_generation_pipeline_service import (
            PlanGenerationPipelineService,
        )

        return PlanGenerationPipelineService(db_path=self._db_path, clock=self._clock).resume_scheduling(
            participant_id=participant_id, attempt_id=attempt_id, now=now
        )
