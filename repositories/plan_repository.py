from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path

from db.connection import (
    connect,
    transaction,
)
from domain.enums import (
    AttemptStage,
    AttemptStatus,
    PlanItemOrigin,
    PlanningTimeMode,
)
from domain.errors import (
    DomainValidationError,
)
from domain.models import (
    Plan,
    PlanItem,
)
from domain.time_rules import (
    from_db_utc,
    to_db_utc,
    to_jst,
)
from planning.daily_plan_allocator import DailyPlanTask
from planning.placement_engine import (
    ScheduledChunk,
)
from planning.replan_rules import (
    CarryForwardPlanItem,
)
from planning.target_coverage import validate_covered_target_ids
from repositories.plan_generation_attempt_repository import (
    PlanGenerationAttemptRepository,
)
from repositories.plan_generation_snapshot import (
    assert_plan_snapshot,
    item_signature,
    save_item_reason,
    save_reflection_method,
)


class PlanRepository:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(
            db_path
        )

    def clear_plans(self, *, participant_id: str, now: datetime) -> bool:
        cleared_at = to_db_utc(now)
        with transaction(self._db_path) as connection:
            # Clear all unexpired versions so a superseded plan cannot reappear.
            cleared = connection.execute(
                """
                UPDATE plans
                SET cleared_at = ?
                WHERE participant_id = ? AND horizon_end > ? AND cleared_at IS NULL
                """,
                (cleared_at, participant_id, cleared_at),
            )
            stopped = connection.execute(
                """
                UPDATE plan_generation_attempts
                SET status = ?, updated_at = ?, completed_at = ?, error_type = ?
                WHERE participant_id = ? AND status = ?
                """,
                (
                    AttemptStatus.ABANDONED.value,
                    cleared_at,
                    cleared_at,
                    "PlanCleared",
                    participant_id,
                    AttemptStatus.IN_PROGRESS.value,
                ),
            )
            if stopped.rowcount:
                connection.execute("""UPDATE ai_interactions SET status='FAILED', error_type='PlanCleared'
                    WHERE participant_id=? AND status='RUNNING' AND attempt_id IN (
                        SELECT id FROM plan_generation_attempts WHERE participant_id=? AND status='ABANDONED' AND error_type='PlanCleared')""",
                    (participant_id, participant_id))
            return cleared.rowcount > 0 or stopped.rowcount > 0

    def save_generated_plan_atomic(
        self,
        *,
        participant_id: str,
        attempt_id: int,
        effective_from: datetime,
        horizon_end: datetime,
        scheduled_chunks: Sequence[
            ScheduledChunk
        ],
        carried_items: Sequence[
            CarryForwardPlanItem
        ] = (),
        time_mode: PlanningTimeMode = PlanningTimeMode.DETAILED,
        daily_target_minutes: int | None = None,
        weekend_target_minutes: int | None = None,
        now: datetime,
        expected_snapshot: str | None = None,
        required_target_ids: Sequence[int] | set[int] = (),
    ) -> Plan:
        with transaction(
            self._db_path, immediate=True
        ) as connection:
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            attempt = (
                PlanGenerationAttemptRepository
                .assert_in_progress_in_transaction(
                    connection,
                    participant_id=(
                        participant_id
                    ),
                    attempt_id=(
                        attempt_id
                    ),
                    expected_stage=(
                        AttemptStage
                        .SCHEDULING
                    ),
                )
            )

            (
                PlanGenerationAttemptRepository
                .assert_source_version_in_transaction(
                    connection,
                    participant_id=(
                        participant_id
                    ),
                    attempt=attempt,
                )
            )

            row = connection.execute(
                """
                SELECT
                    COALESCE(
                        MAX(version_no),
                        0
                    ) + 1 AS next_version_no
                FROM plans
                WHERE participant_id = ?
                """,
                (
                    participant_id,
                ),
            ).fetchone()

            if row is None:
                raise RuntimeError(
                    "failed to allocate "
                    "Plan version"
                )

            next_version_no = int(
                row[
                    "next_version_no"
                ]
            )

            cursor = connection.execute(
                """
                INSERT INTO plans (
                    participant_id,
                    version_no,
                    created_at,
                    effective_from,
                    horizon_end,
                    source_planning_data_version,
                    planning_time_mode,
                    daily_target_minutes,
                    weekend_target_minutes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    participant_id,
                    next_version_no,
                    to_db_utc(
                        now
                    ),
                    to_db_utc(
                        effective_from
                    ),
                    to_db_utc(
                        horizon_end
                    ),
                    (
                        attempt
                        .source_planning_data_version
                    ),
                    time_mode.value,
                    daily_target_minutes,
                    weekend_target_minutes,
                ),
            )

            plan_id = (
                cursor.lastrowid
            )

            if plan_id is None:
                raise RuntimeError(
                    "failed to insert Plan"
                )

            # ==========================================
            # carry-forward USER_MODIFIED
            # ==========================================

            for carried in sorted(
                carried_items,
                key=lambda item: (
                    item.start_at,
                    item.end_at,
                    item.source_plan_item_id,
                ),
            ):
                target_exists = (
                    connection.execute(
                        """
                        SELECT 1
                        FROM study_targets
                        WHERE participant_id = ?
                        AND id = ?
                        """,
                        (
                            participant_id,
                            carried.study_target_id,
                        ),
                    ).fetchone()
                )

                if target_exists is None:
                    raise DomainValidationError(
                        "carry-forward item "
                        "references invalid "
                        "StudyTarget"
                    )

                connection.execute(
                    """
                    INSERT INTO plan_items (
                        plan_id,
                        study_target_id,
                        start_at,
                        end_at,
                        origin,
                        is_cancelled,
                        cancelled_at,
                        carried_from_plan_item_id,
                        planned_minutes,
                        range_start,
                        range_end,
                        work_description,
                        review_minutes,
                        created_at
                    )
                    VALUES (
                        ?, ?, ?, ?, ?,
                        0,
                        NULL,
                        ?,
                        ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        plan_id,
                        carried.study_target_id,
                        to_db_utc(
                            carried.start_at
                        ),
                        to_db_utc(
                            carried.end_at
                        ),
                        (
                            PlanItemOrigin
                            .USER_MODIFIED
                            .value
                        ),
                        (
                            carried
                            .source_plan_item_id
                        ),
                        carried.planned_minutes,
                        carried.range_start,
                        carried.range_end,
                        carried.work_description,
                        carried.review_minutes,
                        to_db_utc(
                            now
                        ),
                    ),
                )

            # ==========================================
            # newly generated PlanItems
            # ==========================================

            for placement in sorted(
                scheduled_chunks,
                key=lambda item: (
                    item.start_at,
                    item.end_at,
                    item.chunk.chunk_id,
                ),
            ):
                target_exists = (
                    connection.execute(
                        """
                        SELECT 1
                        FROM study_targets
                        WHERE participant_id = ?
                        AND id = ?
                        """,
                        (
                            participant_id,
                            (
                                placement
                                .chunk
                                .study_target_id
                            ),
                        ),
                    ).fetchone()
                )

                if target_exists is None:
                    raise DomainValidationError(
                        "ScheduledChunk references "
                        "StudyTarget outside participant"
                    )

                item_cursor = connection.execute(
                    """
                    INSERT INTO plan_items (
                        plan_id,
                        study_target_id,
                        start_at,
                        end_at,
                        origin,
                        is_cancelled,
                        cancelled_at,
                        carried_from_plan_item_id,
                        planned_minutes,
                        range_start,
                        range_end,
                        work_description,
                        review_minutes,
                        study_cycle,
                        created_at
                    )
                    VALUES (
                        ?, ?, ?, ?, ?,
                        0,
                        NULL,
                        NULL,
                        ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        plan_id,
                        (
                            placement
                            .chunk
                            .study_target_id
                        ),
                        to_db_utc(
                            placement.start_at
                        ),
                        to_db_utc(
                            placement.end_at
                        ),
                        (
                            PlanItemOrigin
                            .SYSTEM_GENERATED
                            .value
                        ),
                        (
                            placement
                            .chunk
                            .scheduled_duration_minutes
                        ),
                        (
                            placement
                            .chunk
                            .range_start
                        ),
                        (
                            placement
                            .chunk
                            .range_end
                        ),
                        placement.work_description,
                        placement.review_minutes,
                        placement.chunk.study_cycle,
                        to_db_utc(
                            now
                        ),
                    ),
                )

                save_item_reason(connection, item_cursor.lastrowid, placement.reason)
                if placement.reflection_method:
                    save_reflection_method(connection, participant_id, item_cursor.lastrowid, placement.reflection_method)

            # Check the rows actually inserted into this new plan inside the
            # same transaction, before publishing a successful attempt.
            coverage_rows = connection.execute(
                """SELECT DISTINCT study_target_id FROM plan_items
                   WHERE plan_id = ? AND is_cancelled = 0 AND planned_minutes > 0
                     AND start_at >= ? AND end_at <= ? AND start_at < end_at""",
                (plan_id, to_db_utc(effective_from), to_db_utc(horizon_end)),
            ).fetchall()
            validate_covered_target_ids(required_target_ids, (row["study_target_id"] for row in coverage_rows))

            cursor = connection.execute(
                """
                UPDATE plan_generation_attempts
                SET
                    status = ?,
                    updated_at = ?,
                    completed_at = ?,
                    error_type = NULL,
                    resulting_plan_id = ?
                WHERE participant_id = ?
                AND id = ?
                AND status = ?
                AND stage = ?
                """,
                (
                    AttemptStatus
                    .SUCCEEDED
                    .value,
                    to_db_utc(
                        now
                    ),
                    to_db_utc(
                        now
                    ),
                    plan_id,
                    participant_id,
                    attempt_id,
                    AttemptStatus
                    .IN_PROGRESS
                    .value,
                    AttemptStage
                    .SCHEDULING
                    .value,
                ),
            )

            if cursor.rowcount != 1:
                raise RuntimeError(
                    "failed to complete Attempt"
                )

        return Plan(
            id=int(
                plan_id
            ),
            participant_id=(
                participant_id
            ),
            version_no=(
                next_version_no
            ),
            created_at=now,
            effective_from=(
                effective_from
            ),
            horizon_end=(
                horizon_end
            ),
            source_planning_data_version=(
                attempt
                .source_planning_data_version
            ),
            time_mode=time_mode,
            daily_target_minutes=daily_target_minutes,
            weekend_target_minutes=weekend_target_minutes,
        )

    def save_generated_daily_plan_atomic(
        self,
        *,
        participant_id: str,
        attempt_id: int,
        effective_from: datetime,
        horizon_end: datetime,
        tasks: Sequence[DailyPlanTask],
        time_mode: PlanningTimeMode,
        daily_target_minutes: int | None,
        weekend_target_minutes: int | None = None,
        now: datetime,
        expected_snapshot: str | None = None,
        required_target_ids: Sequence[int] | set[int] = (),
    ) -> Plan:
        if time_mode == PlanningTimeMode.DETAILED:
            raise DomainValidationError("daily plan requires a daily time mode")
        if time_mode == PlanningTimeMode.DAILY_TARGET and (
            daily_target_minutes is None
            or daily_target_minutes <= 0
            or daily_target_minutes % 5 != 0
        ):
            raise DomainValidationError("invalid daily target")
        if weekend_target_minutes is None:
            weekend_target_minutes = daily_target_minutes
        if weekend_target_minutes is not None and (
            weekend_target_minutes <= 0 or weekend_target_minutes % 5 != 0
        ):
            raise DomainValidationError("invalid weekend target")

        with transaction(self._db_path, immediate=True) as connection:
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            attempt = PlanGenerationAttemptRepository.assert_in_progress_in_transaction(
                connection,
                participant_id=participant_id,
                attempt_id=attempt_id,
                expected_stage=AttemptStage.SCHEDULING,
            )
            PlanGenerationAttemptRepository.assert_source_version_in_transaction(
                connection,
                participant_id=participant_id,
                attempt=attempt,
            )
            next_version = connection.execute(
                """
                SELECT COALESCE(MAX(version_no), 0) + 1 AS next_version_no
                FROM plans
                WHERE participant_id = ?
                """,
                (participant_id,),
            ).fetchone()["next_version_no"]
            cursor = connection.execute(
                """
                INSERT INTO plans (
                    participant_id, version_no, created_at, effective_from,
                    horizon_end, source_planning_data_version,
                    planning_time_mode, daily_target_minutes, weekend_target_minutes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    participant_id,
                    int(next_version),
                    to_db_utc(now),
                    to_db_utc(effective_from),
                    to_db_utc(horizon_end),
                    attempt.source_planning_data_version,
                    time_mode.value,
                    daily_target_minutes,
                    weekend_target_minutes,
                ),
            )
            plan_id = cursor.lastrowid
            if plan_id is None:
                raise RuntimeError("failed to insert daily Plan")

            seen_positions: set[tuple[date, int]] = set()
            for task in tasks:
                if not (
                    to_jst(effective_from).date()
                    <= task.study_date
                    < to_jst(horizon_end).date()
                ):
                    raise DomainValidationError(
                        "daily task date is outside the plan horizon"
                    )
                position = (task.study_date, task.sequence_in_day)
                if position in seen_positions:
                    raise DomainValidationError(
                        "daily task sequence must be unique per date"
                    )
                seen_positions.add(position)
                if task.planned_minutes <= 0:
                    raise DomainValidationError(
                        "daily task estimate must be positive"
                    )
                target_exists = connection.execute(
                    """
                    SELECT 1 FROM study_targets
                    WHERE participant_id = ? AND id = ?
                    """,
                    (participant_id, task.study_target_id),
                ).fetchone()
                if target_exists is None:
                    raise DomainValidationError(
                        "daily task references a target outside participant"
                    )
                item_cursor = connection.execute(
                    """
                    INSERT INTO plan_items (
                        plan_id, study_target_id, start_at, end_at,
                        study_date, sequence_in_day, work_description,
                        origin, is_cancelled, cancelled_at,
                        carried_from_plan_item_id, planned_minutes,
                        range_start, range_end, review_minutes, study_cycle, created_at
                    )
                    VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, 0, NULL, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        plan_id,
                        task.study_target_id,
                        task.study_date.isoformat(),
                        task.sequence_in_day,
                        task.work_description,
                        PlanItemOrigin.SYSTEM_GENERATED.value,
                        task.planned_minutes,
                        task.range_start,
                        task.range_end,
                        task.review_minutes,
                        task.study_cycle,
                        to_db_utc(now),
                    ),
                )

                save_item_reason(connection, item_cursor.lastrowid, task.reason)
                if task.reflection_method:
                    save_reflection_method(connection, participant_id, item_cursor.lastrowid, task.reflection_method)

            # Check the rows actually inserted into this new plan inside the
            # same transaction, before publishing a successful attempt.
            coverage_rows = connection.execute(
                """SELECT DISTINCT study_target_id FROM plan_items
                   WHERE plan_id = ? AND is_cancelled = 0 AND planned_minutes > 0
                     AND study_date >= ? AND study_date < ?""",
                (plan_id, to_jst(effective_from).date().isoformat(), to_jst(horizon_end).date().isoformat()),
            ).fetchall()
            validate_covered_target_ids(required_target_ids, (row["study_target_id"] for row in coverage_rows))

            cursor = connection.execute(
                """
                UPDATE plan_generation_attempts
                SET status = ?, updated_at = ?, completed_at = ?,
                    error_type = NULL, resulting_plan_id = ?
                WHERE participant_id = ? AND id = ? AND status = ? AND stage = ?
                """,
                (
                    AttemptStatus.SUCCEEDED.value,
                    to_db_utc(now),
                    to_db_utc(now),
                    plan_id,
                    participant_id,
                    attempt_id,
                    AttemptStatus.IN_PROGRESS.value,
                    AttemptStage.SCHEDULING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("failed to complete daily Plan attempt")

        return Plan(
            id=int(plan_id),
            participant_id=participant_id,
            version_no=int(next_version),
            created_at=now,
            effective_from=effective_from,
            horizon_end=horizon_end,
            source_planning_data_version=attempt.source_planning_data_version,
            time_mode=time_mode,
            daily_target_minutes=daily_target_minutes,
            weekend_target_minutes=weekend_target_minutes,
        )

    def list_by_participant(
        self,
        participant_id: str,
        *,
        include_cleared: bool = True,
    ) -> list[Plan]:
        connection = connect(
            self._db_path
        )

        try:
            rows = connection.execute(
                """
                SELECT
                    id,
                    participant_id,
                    version_no,
                    created_at,
                    effective_from,
                    horizon_end,
                    source_planning_data_version,
                    planning_time_mode,
                    daily_target_minutes,
                    weekend_target_minutes
                FROM plans
                WHERE participant_id = ?
                  AND (? OR cleared_at IS NULL)
                ORDER BY version_no
                """,
                (
                    participant_id,
                    include_cleared,
                ),
            ).fetchall()

            return [
                Plan(
                    id=int(
                        row["id"]
                    ),
                    participant_id=str(
                        row[
                            "participant_id"
                        ]
                    ),
                    version_no=int(
                        row[
                            "version_no"
                        ]
                    ),
                    created_at=(
                        from_db_utc(
                            row[
                                "created_at"
                            ]
                        )
                    ),
                    effective_from=(
                        from_db_utc(
                            row[
                                "effective_from"
                            ]
                        )
                    ),
                    horizon_end=(
                        from_db_utc(
                            row[
                                "horizon_end"
                            ]
                        )
                    ),
                    source_planning_data_version=int(
                        row[
                            "source_planning_data_version"
                        ]
                    ),
                    time_mode=PlanningTimeMode(
                        row["planning_time_mode"]
                    ),
                    daily_target_minutes=(
                        int(row["daily_target_minutes"])
                        if row["daily_target_minutes"] is not None
                        else None
                    ),
                    weekend_target_minutes=row["weekend_target_minutes"],
                )
                for row in rows
            ]

        finally:
            connection.close()

    def list_items(
        self,
        *,
        participant_id: str,
        plan_id: int,
    ) -> list[PlanItem]:
        """
        Plan自体もparticipant scopeしてから
        PlanItemsを取得する。
        """
        connection = connect(
            self._db_path
        )

        try:
            rows = connection.execute(
                """
                SELECT
                    pi.id,
                    pi.plan_id,
                    pi.study_target_id,
                    pi.start_at,
                    pi.end_at,
                    pi.study_date,
                    pi.sequence_in_day,
                    pi.work_description,
                    pi.review_minutes,
                    pi.study_cycle,
                    pi.origin,
                    pi.is_cancelled,
                    pi.cancelled_at,
                    pi.carried_from_plan_item_id,
                    pi.planned_minutes,
                    pi.range_start,
                    pi.range_end
                FROM plan_items AS pi
                JOIN plans AS p
                  ON p.id = pi.plan_id
                WHERE p.participant_id = ?
                  AND p.id = ?
                ORDER BY
                    COALESCE(pi.study_date, pi.start_at),
                    COALESCE(pi.sequence_in_day, 0),
                    pi.id
                """,
                (
                    participant_id,
                    plan_id,
                ),
            ).fetchall()

            return [
                PlanItem(
                    id=int(
                        row["id"]
                    ),
                    plan_id=int(
                        row["plan_id"]
                    ),
                    study_target_id=int(
                        row[
                            "study_target_id"
                        ]
                    ),
                    start_at=(
                        from_db_utc(row["start_at"])
                        if row["start_at"] is not None
                        else None
                    ),
                    end_at=(
                        from_db_utc(row["end_at"])
                        if row["end_at"] is not None
                        else None
                    ),
                    origin=PlanItemOrigin(
                        row["origin"]
                    ),
                    study_cycle=row["study_cycle"],
                    planned_minutes=int(
                        row[
                            "planned_minutes"
                        ]
                    ),
                    range_start=(
                        int(
                            row[
                                "range_start"
                            ]
                        )
                        if (
                            row[
                                "range_start"
                            ]
                            is not None
                        )
                        else None
                    ),
                    range_end=(
                        int(
                            row[
                                "range_end"
                            ]
                        )
                        if (
                            row[
                                "range_end"
                            ]
                            is not None
                        )
                        else None
                    ),
                    study_date=(
                        date.fromisoformat(row["study_date"])
                        if row["study_date"] is not None
                        else None
                    ),
                    sequence_in_day=(
                        int(row["sequence_in_day"])
                        if row["sequence_in_day"] is not None
                        else None
                    ),
                    work_description=row["work_description"],
                    review_minutes=row["review_minutes"],
                    is_cancelled=bool(
                        row[
                            "is_cancelled"
                        ]
                    ),
                    cancelled_at=(
                        from_db_utc(
                            row[
                                "cancelled_at"
                            ]
                        )
                        if (
                            row[
                                "cancelled_at"
                            ]
                            is not None
                        )
                        else None
                    ),
                    carried_from_plan_item_id=(
                        int(
                            row[
                                "carried_from_plan_item_id"
                            ]
                        )
                        if (
                            row[
                                "carried_from_plan_item_id"
                            ]
                            is not None
                        )
                        else None
                    ),
                )
                for row in rows
            ]

        finally:
            connection.close()

    def uses_reference_allocation(self, *, participant_id: str, plan_id: int) -> bool:
        connection = connect(self._db_path)
        try:
            row = connection.execute(
                """
                SELECT ai.error_type
                FROM plans p
                JOIN plan_generation_attempts a ON a.resulting_plan_id = p.id
                JOIN ai_interactions ai ON ai.attempt_id = a.id
                WHERE p.id = ? AND p.participant_id = ? AND a.participant_id = ?
                  AND ai.participant_id = ? AND a.status = 'SUCCEEDED'
                  AND ai.operation_type = 'PLANNING_GENERATION'
                  AND ai.prompt_version LIKE 'planning-days-%'
                  AND ai.status IN ('SUCCEEDED', 'SKIPPED')
                ORDER BY ai.id DESC LIMIT 1
                """,
                (plan_id, participant_id, participant_id, participant_id),
            ).fetchone()
            return row is not None and row["error_type"] == "VALIDATED_REFERENCE_FALLBACK"
        finally:
            connection.close()

    def list_item_reasons(self, *, participant_id: str, plan_id: int) -> dict[int, str]:
        connection = connect(self._db_path)
        try:
            rows = connection.execute("""
                SELECT pi.*, r.reason, r.item_signature
                FROM plan_items pi JOIN plans p ON p.id = pi.plan_id
                JOIN plan_item_reasons r ON r.plan_item_id = pi.id
                JOIN plan_generation_attempts a ON a.resulting_plan_id = p.id
                WHERE p.id = ? AND p.participant_id = ? AND a.participant_id = ?
                  AND a.status = 'SUCCEEDED' AND pi.is_cancelled = 0
                  AND p.cleared_at IS NULL AND pi.origin = 'SYSTEM_GENERATED'
                """, (plan_id, participant_id, participant_id))
            return {int(row["id"]): row["reason"] for row in rows
                    if item_signature(row) == row["item_signature"]}
        finally:
            connection.close()
