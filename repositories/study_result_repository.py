from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ai.errors import (
    PlanningDataChangedError,
)
from db.connection import (
    connect,
    transaction,
)
from domain.enums import (
    PlanItemOrigin,
    PlanningTimeMode,
    StudyResultStatus,
)
from domain.errors import (
    DomainValidationError,
)
from domain.models import (
    Plan,
    PlanItem,
    StudyResult,
)
from domain.plan_item_grouping import plan_item_study_date
from domain.time_rules import (
    JST,
    from_db_utc,
    to_db_utc,
    to_jst,
)
from planning.progress_sync import (
    ProgressSyncCandidate,
    ProgressSyncDecision,
)
from planning.study_result_errors import (
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
    StudyResultNotFoundError,
)
from repositories.mana_motivation_repository import study_result_transaction
from repositories.plan_generation_snapshot import assert_plan_snapshot

ADJUSTMENT_PROGRESS_SYNC = (
    "PROGRESS_SYNC"
)


class StudyResultRepository:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(
            db_path
        )

    # =====================================================
    # Read
    # =====================================================

    def list_plan_results(self, *, participant_id: str, plan_id: int) -> dict[int, StudyResult]:
        connection = connect(self._db_path)
        try:
            rows = connection.execute(
                """
                SELECT sr.* FROM study_results AS sr
                JOIN plan_items AS pi ON pi.id = sr.plan_item_id
                JOIN plans AS p ON p.id = pi.plan_id
                WHERE sr.participant_id = ? AND p.participant_id = ? AND p.id = ?
                """,
                (participant_id, participant_id, plan_id),
            ).fetchall()
            return {row["plan_item_id"]: self._row_to_result(row) for row in rows}
        finally:
            connection.close()

    def list_recorded_items(self, *, participant_id: str) -> list[tuple[PlanItem, StudyResult]]:
        connection = connect(self._db_path)
        try:
            rows = connection.execute(
                """
                SELECT pi.*, sr.id AS result_id, sr.participant_id, sr.plan_item_id,
                       sr.status, sr.actual_end_position, sr.actual_minutes,
                       sr.time_feeling, sr.memo
                FROM study_results sr
                JOIN plan_items pi ON pi.id = sr.plan_item_id AND pi.study_target_id = sr.study_target_id
                JOIN plans p ON p.id = pi.plan_id
                JOIN study_targets st ON st.id = pi.study_target_id
                WHERE sr.participant_id = ? AND p.participant_id = ? AND st.participant_id = ?
                ORDER BY p.version_no, COALESCE(pi.study_date, pi.start_at),
                         COALESCE(pi.sequence_in_day, 0), pi.id
                """,
                (participant_id, participant_id, participant_id),
            ).fetchall()
            return [
                (self._row_to_plan_item(row), self._row_to_result(row, result_id=row["result_id"]))
                for row in rows
            ]
        finally:
            connection.close()

    def list_day_results(self, *, participant_id: str, day: date) -> list[StudyResult]:
        start = datetime.combine(day, time.min, JST)
        connection = connect(self._db_path)
        try:
            rows = connection.execute(
                """
                SELECT sr.* FROM study_results AS sr
                JOIN plan_items AS pi ON pi.id = sr.plan_item_id
                JOIN plans AS p ON p.id = pi.plan_id
                WHERE sr.participant_id = ? AND p.participant_id = ?
                  AND (pi.study_date = ? OR (pi.start_at >= ? AND pi.start_at < ?))
                """,
                (participant_id, participant_id, day.isoformat(),
                 to_db_utc(start), to_db_utc(start + timedelta(days=1))),
            ).fetchall()
            return [self._row_to_result(row) for row in rows]
        finally:
            connection.close()

    def claim_reflection_offer(
        self, *, participant_id: str, now: datetime, completed_item_id: int | None = None,
    ) -> bool:
        today = to_jst(now).date()
        start = datetime.combine(today, time.min, JST)
        now_text = to_db_utc(now)
        today_text = today.isoformat()
        with transaction(self._db_path) as connection:
            cursor = connection.execute(
                """
                WITH current_plan AS (
                    SELECT id, horizon_end FROM plans
                    WHERE participant_id = ? AND effective_from <= ? AND cleared_at IS NULL
                    ORDER BY version_no DESC LIMIT 1
                ), today_tasks AS (
                    SELECT pi.id, sr.status
                    FROM current_plan AS p
                    JOIN plan_items AS pi ON pi.plan_id = p.id
                    JOIN study_targets AS st ON st.id = pi.study_target_id AND st.participant_id = ?
                    LEFT JOIN study_results AS sr ON sr.plan_item_id = pi.id
                        AND sr.participant_id = st.participant_id
                    WHERE p.horizon_end > ? AND pi.is_cancelled = 0 AND st.archived_at IS NULL
                      AND (pi.study_date = ? OR (pi.study_date IS NULL AND pi.start_at >= ? AND pi.start_at < ?))
                      AND NOT EXISTS (SELECT 1 FROM plan_items moved
                                      WHERE moved.plan_id = pi.plan_id AND moved.is_cancelled = 0
                                        AND moved.origin = 'USER_CREATED' AND moved.carried_from_plan_item_id = pi.id)
                )
                UPDATE participants SET last_chat_reflection_offer_date = ?
                WHERE id = ? AND (last_chat_reflection_offer_date IS NULL
                                  OR last_chat_reflection_offer_date < ?)
                  AND (? IS NULL OR (
                      EXISTS (SELECT 1 FROM today_tasks WHERE id = ? AND status = 'COMPLETED')
                      AND NOT EXISTS (SELECT 1 FROM today_tasks WHERE status IS NOT 'COMPLETED')
                  ))
                RETURNING id
                """,
                (
                    participant_id, now_text, participant_id, now_text, today_text,
                    to_db_utc(start), to_db_utc(start + timedelta(days=1)),
                    today_text, participant_id, today_text, completed_item_id, completed_item_id,
                ),
            )
            return cursor.fetchone() is not None

    def suppress_reflection_offer(self, *, participant_id: str, day: date) -> None:
        with transaction(self._db_path) as connection:
            connection.execute("""
                UPDATE participants SET last_chat_reflection_offer_date = ?
                WHERE id = ? AND (last_chat_reflection_offer_date IS NULL OR last_chat_reflection_offer_date < ?)
            """, (day.isoformat(), participant_id, day.isoformat()))

    def get_plan_item(
        self,
        *,
        participant_id: str,
        plan_item_id: int,
    ) -> PlanItem | None:
        connection = connect(
            self._db_path
        )

        try:
            row = connection.execute(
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
                  AND pi.id = ?
                """,
                (
                    participant_id,
                    plan_item_id,
                ),
            ).fetchone()

            if row is None:
                return None

            return self._row_to_plan_item(
                row
            )

        finally:
            connection.close()

    def get_by_plan_item(
        self,
        *,
        participant_id: str,
        plan_item_id: int,
    ) -> StudyResult | None:
        connection = connect(
            self._db_path
        )

        try:
            row = connection.execute(
                """
                SELECT
                    id,
                    participant_id,
                    plan_item_id,
                    study_target_id,
                    status,
                    actual_end_position,
                    actual_minutes,
                    time_feeling,
                    memo
                FROM study_results
                WHERE participant_id = ?
                  AND plan_item_id = ?
                """,
                (
                    participant_id,
                    plan_item_id,
                ),
            ).fetchone()

            if row is None:
                return None

            return self._row_to_result(
                row
            )

        finally:
            connection.close()

    def has_later_result(
        self,
        *,
        participant_id: str,
        study_target_id: int,
        plan_item_id: int,
        ignore_not_done: bool = False,
    ) -> bool:
        """
        同StudyTargetについて、
        chronologicalに後のPlanItemに
        StudyResultが存在するか。
        """
        connection = connect(
            self._db_path
        )

        try:
            current = connection.execute(
                """
                SELECT
                    pi.start_at,
                    pi.study_date,
                    pi.sequence_in_day,
                    pi.id
                FROM plan_items AS pi
                JOIN plans AS p
                  ON p.id = pi.plan_id
                WHERE p.participant_id = ?
                  AND pi.id = ?
                  AND pi.study_target_id = ?
                """,
                (
                    participant_id,
                    plan_item_id,
                    study_target_id,
                ),
            ).fetchone()

            if current is None:
                raise DomainValidationError(
                    "PlanItem not found"
                )

            row = connection.execute(
                """
                SELECT 1
                FROM study_results AS sr
                JOIN plan_items AS pi
                  ON pi.id = sr.plan_item_id
                JOIN plans AS p
                  ON p.id = pi.plan_id
                WHERE sr.participant_id = ?
                  AND sr.study_target_id = ?
                  AND (? = 0 OR sr.status != 'NOT_DONE')
                  AND (
                    COALESCE(pi.study_date, substr(pi.start_at, 1, 10)) >
                        COALESCE(?, substr(?, 1, 10))
                    OR (
                        COALESCE(pi.study_date, substr(pi.start_at, 1, 10)) =
                            COALESCE(?, substr(?, 1, 10))
                        AND COALESCE(
                            pi.sequence_in_day,
                            CAST(strftime('%H%M', pi.start_at) AS INTEGER),
                            0
                        ) > COALESCE(
                            ?,
                            CAST(strftime('%H%M', ?) AS INTEGER),
                            0
                        )
                    )
                    OR (
                        COALESCE(pi.study_date, substr(pi.start_at, 1, 10)) =
                            COALESCE(?, substr(?, 1, 10))
                        AND COALESCE(
                            pi.sequence_in_day,
                            CAST(strftime('%H%M', pi.start_at) AS INTEGER),
                            0
                        ) = COALESCE(
                            ?,
                            CAST(strftime('%H%M', ?) AS INTEGER),
                            0
                        )
                        AND pi.id > ?
                    )
                  )
                LIMIT 1
                """,
                (
                    participant_id,
                    study_target_id,
                    int(ignore_not_done),
                    current["study_date"],
                    current["start_at"],
                    current["study_date"],
                    current["start_at"],
                    current["sequence_in_day"],
                    current["start_at"],
                    current["study_date"],
                    current["start_at"],
                    current["sequence_in_day"],
                    current["start_at"],
                    plan_item_id,
                ),
            ).fetchone()

            return row is not None

        finally:
            connection.close()

    # =====================================================
    # UNRECORDED
    # =====================================================

    def find_material_unrecorded_started(
        self,
        *,
        participant_id: str,
        now: datetime,
        include_configured_themes: bool = False,
    ) -> list[PlanItem]:
        """
        現在選択されるPlanについて、
        start済みのMaterial PlanItemで

        - cancelledでない
        - resultがない

        ものを返す。
        """
        connection = connect(
            self._db_path
        )

        try:
            plan_row = connection.execute(
                """
                SELECT
                    id,
                    horizon_end
                FROM plans
                WHERE participant_id = ?
                  AND effective_from <= ?
                  AND cleared_at IS NULL
                ORDER BY version_no DESC
                LIMIT 1
                """,
                (
                    participant_id,
                    to_db_utc(
                        now
                    ),
                ),
            ).fetchone()

            if plan_row is None:
                return []

            if (
                now
                >= from_db_utc(
                    plan_row[
                        "horizon_end"
                    ]
                )
            ):
                # no-fallback。
                return []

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
                JOIN study_targets AS st
                  ON st.id = pi.study_target_id
                LEFT JOIN study_results AS sr
                  ON sr.plan_item_id = pi.id
                WHERE pi.plan_id = ?
                  AND st.participant_id = ?
                  AND (st.kind = 'MATERIAL' OR (? AND st.study_cadence IS NOT NULL))
                  AND st.archived_at IS NULL
                  AND st.completed_at IS NULL
                  AND pi.is_cancelled = 0
                                    AND sr.id IS NULL
                                    AND (
                                                (pi.study_date IS NOT NULL AND pi.study_date <= ?)
                                                OR (pi.start_at IS NOT NULL AND pi.start_at <= ?)
                                    )
                ORDER BY
                                        COALESCE(pi.study_date, pi.start_at),
                                        COALESCE(pi.sequence_in_day, 0),
                    pi.id
                """,
                (
                    int(
                        plan_row["id"]
                    ),
                    participant_id,
                    int(include_configured_themes),
                    to_jst(now).date().isoformat(),
                    to_db_utc(
                        now
                    ),
                ),
            ).fetchall()

            return [
                self._row_to_plan_item(
                    row
                )
                for row in rows
            ]

        finally:
            connection.close()

    # =====================================================
    # PROGRESS_SYNC candidate load
    # =====================================================

    def load_progress_sync_candidates(
        self,
        *,
        participant_id: str,
        study_target_id: int,
        now: datetime,
        source_planning_data_version: int,
        exclude_plan_item_id: int | None = None,
    ) -> tuple[
        ProgressSyncCandidate,
        ...,
    ]:
        connection = connect(
            self._db_path
        )

        try:
            plan_rows = connection.execute(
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
                  AND horizon_end > ?
                  AND source_planning_data_version = ?
                  AND cleared_at IS NULL
                ORDER BY version_no
                """,
                (
                    participant_id,
                    to_db_utc(
                        now
                    ),
                    source_planning_data_version,
                ),
            ).fetchall()

            plans = [
                self._row_to_plan(
                    row
                )
                for row in plan_rows
            ]

            active_now = [
                plan
                for plan in plans
                if plan.effective_from <= now
            ]

            selected_current = (
                max(
                    active_now,
                    key=lambda plan: (
                        plan.version_no
                    ),
                )
                if active_now
                else None
            )

            candidates: list[
                Plan
            ] = []

            if selected_current is not None:
                candidates.append(
                    selected_current
                )

            candidates.extend(
                plan
                for plan in plans
                if plan.effective_from > now
            )

            result: list[
                ProgressSyncCandidate
            ] = []

            for plan in candidates:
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
                    WHERE pi.plan_id = ?
                      AND pi.study_target_id = ?
                      AND pi.is_cancelled = 0
                      AND pi.id IS NOT ?
                      AND NOT EXISTS (SELECT 1 FROM study_results WHERE plan_item_id = pi.id)
                                            AND (
                                                        (pi.study_date IS NOT NULL AND pi.study_date > ?)
                                                        OR (pi.start_at IS NOT NULL AND pi.start_at > ?)
                                            )
                    ORDER BY
                                                COALESCE(pi.study_date, pi.start_at),
                                                COALESCE(pi.sequence_in_day, 0),
                        pi.id
                    """,
                    (
                        plan.id,
                        study_target_id,
                        exclude_plan_item_id,
                        to_jst(now).date().isoformat(),
                        to_db_utc(
                            now
                        ),
                    ),
                ).fetchall()

                result.append(
                    ProgressSyncCandidate(
                        plan=plan,
                        future_plan_items=tuple(
                            self._row_to_plan_item(
                                row
                            )
                            for row in rows
                        ),
                    )
                )

            return tuple(
                result
            )

        finally:
            connection.close()

    def insert_group_results_atomic(
        self,
        *,
        participant_id: str,
        results: tuple[StudyResult, ...],
        expected_snapshot: str,
        expected_planning_data_version: int,
        now: datetime,
        record_day: date,
        new_next_position: int | None = None,
        sync_decisions: tuple[ProgressSyncDecision, ...] = (),
        independent_item_ids: frozenset[int] = frozenset(),
    ) -> tuple[StudyResult, ...]:
        """Save every individual outcome and material progress in one transaction."""
        with study_result_transaction(self._db_path, participant_id, now, record_day=record_day) as connection:
            self._assert_unrecorded(connection, participant_id, tuple(result.plan_item_id for result in results))
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            participant = connection.execute(
                "SELECT planning_data_version FROM participants WHERE id = ?",
                (participant_id,),
            ).fetchone()
            if participant is None or participant["planning_data_version"] != expected_planning_data_version:
                raise PlanningDataChangedError("Study settings changed before group result save")

            saved = []
            timestamp = to_db_utc(now)
            for result in results:
                self._assert_plan_item_owned(
                    connection, participant_id=participant_id, plan_item_id=result.plan_item_id,
                )
                cursor = connection.execute(
                    """INSERT INTO study_results (
                        participant_id, plan_item_id, study_target_id, status,
                        actual_end_position, actual_minutes, time_feeling, memo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
                    (participant_id, result.plan_item_id, result.study_target_id, result.status.value,
                     result.actual_end_position, result.actual_minutes, timestamp, timestamp),
                )
                saved.append(replace(result, id=int(cursor.lastrowid)))
                if result.plan_item_id in independent_item_ids:
                    connection.execute("INSERT INTO independent_material_results VALUES (?)", (cursor.lastrowid,))

            if independent_item_ids:
                self._increment_version(connection, participant_id=participant_id)
            for target_id in {result.study_target_id for result in saved}:
                standalone = any(result.study_target_id == target_id and result.plan_item_id in independent_item_ids
                                 for result in saved)
                self._invalidate_future_session_plans(
                    connection, participant_id, target_id, now, standalone=standalone,
                    version_already_changed=bool(independent_item_ids or new_next_position is not None),
                )

            if new_next_position is not None:
                self._update_material_progress(
                    connection, participant_id=participant_id,
                    study_target_id=results[0].study_target_id,
                    new_next_position=new_next_position, now=now,
                )
                self._increment_version(connection, participant_id=participant_id)
                self._apply_sync_decisions(
                    connection, participant_id=participant_id, decisions=sync_decisions,
                    old_version=expected_planning_data_version,
                    new_version=expected_planning_data_version + 1, now=now,
                )
        return tuple(saved)

    # =====================================================
    # Theme
    # =====================================================

    def insert_theme_result(
        self,
        *,
        participant_id: str,
        plan_item: PlanItem,
        status: StudyResultStatus,
        actual_minutes: int | None,
        time_feeling: str | None,
        memo: str | None,
        now: datetime,
        expected_snapshot: str | None = None,
        expected_planning_data_version: int | None = None,
        actual_end_position: int | None = None,
        independent_material: bool = False,
    ) -> StudyResult:
        with study_result_transaction(
            self._db_path, participant_id, now, record_day=plan_item_study_date(plan_item),
        ) as connection:
            self._assert_unrecorded(connection, participant_id, (plan_item.id,))
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            if expected_planning_data_version is not None:
                participant = connection.execute(
                    "SELECT planning_data_version FROM participants WHERE id = ?", (participant_id,)
                ).fetchone()
                if participant is None or participant["planning_data_version"] != expected_planning_data_version:
                    raise PlanningDataChangedError("Study settings changed before theme result save")
            self._assert_plan_item_owned(
                connection,
                participant_id=(
                    participant_id
                ),
                plan_item_id=(
                    plan_item.id
                ),
            )

            cursor = connection.execute(
                """
                INSERT INTO study_results (
                    participant_id,
                    plan_item_id,
                    study_target_id,
                    status,
                    actual_end_position,
                    actual_minutes,
                    time_feeling,
                    memo,
                    created_at,
                    updated_at
                )
                VALUES (
                    ?, ?, ?, ?,
                    ?,
                    ?, ?, ?, ?, ?
                )
                """,
                (
                    participant_id,
                    plan_item.id,
                    plan_item.study_target_id,
                    status.value,
                    actual_end_position,
                    actual_minutes,
                    time_feeling,
                    memo,
                    to_db_utc(
                        now
                    ),
                    to_db_utc(
                        now
                    ),
                ),
            )

            result_id = (
                cursor.lastrowid
            )

            if result_id is None:
                raise RuntimeError(
                    "failed to insert StudyResult"
                )
            if independent_material:
                connection.execute("INSERT INTO independent_material_results VALUES (?)", (result_id,))
                self._increment_version(connection, participant_id=participant_id)
            if status == StudyResultStatus.COMPLETED or plan_item.study_cycle is not None or independent_material:
                self._invalidate_future_session_plans(
                    connection, participant_id, plan_item.study_target_id, now,
                    standalone=independent_material, version_already_changed=independent_material,
                )

        return StudyResult(
            id=int(
                result_id
            ),
            participant_id=(
                participant_id
            ),
            plan_item_id=(
                plan_item.id
            ),
            study_target_id=(
                plan_item.study_target_id
            ),
            status=status,
            actual_end_position=actual_end_position,
            actual_minutes=(
                actual_minutes
            ),
            time_feeling=(
                time_feeling
            ),
            memo=memo,
        )

    # =====================================================
    # Material
    # =====================================================

    def insert_material_result_atomic(
        self,
        *,
        participant_id: str,
        plan_item: PlanItem,
        status: StudyResultStatus,
        actual_end_position: int | None,
        new_next_position: int,
        expected_old_next_position: int,
        expected_planning_data_version: int,
        sync_decisions: tuple[
            ProgressSyncDecision,
            ...,
        ],
        now: datetime,
        expected_snapshot: str | None = None,
    ) -> StudyResult:
        with study_result_transaction(
            self._db_path, participant_id, now, record_day=plan_item_study_date(plan_item),
        ) as connection:
            self._assert_unrecorded(connection, participant_id, (plan_item.id,))
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            self._assert_material_write_state(
                connection,
                participant_id=(
                    participant_id
                ),
                plan_item=plan_item,
                expected_old_next_position=(
                    expected_old_next_position
                ),
                expected_planning_data_version=(
                    expected_planning_data_version
                ),
            )

            cursor = connection.execute(
                """
                INSERT INTO study_results (
                    participant_id,
                    plan_item_id,
                    study_target_id,
                    status,
                    actual_end_position,
                    actual_minutes,
                    time_feeling,
                    memo,
                    created_at,
                    updated_at
                )
                VALUES (
                    ?, ?, ?, ?, ?,
                    NULL, NULL, NULL,
                    ?, ?
                )
                """,
                (
                    participant_id,
                    plan_item.id,
                    plan_item.study_target_id,
                    status.value,
                    actual_end_position,
                    to_db_utc(
                        now
                    ),
                    to_db_utc(
                        now
                    ),
                ),
            )

            result_id = (
                cursor.lastrowid
            )

            if result_id is None:
                raise RuntimeError(
                    "failed to insert StudyResult"
                )

            new_version = (
                expected_planning_data_version
                + 1
            )

            self._update_material_progress(
                connection,
                participant_id=(
                    participant_id
                ),
                study_target_id=(
                    plan_item.study_target_id
                ),
                new_next_position=(
                    new_next_position
                ),
                now=now,
            )

            self._increment_version(
                connection,
                participant_id=(
                    participant_id
                ),
            )

            self._apply_sync_decisions(
                connection,
                participant_id=(
                    participant_id
                ),
                decisions=(
                    sync_decisions
                ),
                old_version=(
                    expected_planning_data_version
                ),
                new_version=new_version,
                now=now,
            )

        return StudyResult(
            id=int(
                result_id
            ),
            participant_id=(
                participant_id
            ),
            plan_item_id=(
                plan_item.id
            ),
            study_target_id=(
                plan_item.study_target_id
            ),
            status=status,
            actual_end_position=(
                actual_end_position
            ),
            actual_minutes=None,
            time_feeling=None,
            memo=None,
        )

    # =====================================================
    # Correction
    # =====================================================

    def correct_theme_result(
        self,
        *,
        participant_id: str,
        previous: StudyResult,
        status: StudyResultStatus,
        actual_minutes: int | None,
        time_feeling: str | None,
        memo: str | None,
        now: datetime,
        expected_snapshot: str | None = None,
        expected_planning_data_version: int | None = None,
        actual_end_position: int | None = None,
        retract: bool = False,
        independent_material: bool = False,
    ) -> StudyResult:
        updated = StudyResult(
            id=previous.id,
            participant_id=(
                previous.participant_id
            ),
            plan_item_id=(
                previous.plan_item_id
            ),
            study_target_id=(
                previous.study_target_id
            ),
            status=status,
            actual_end_position=actual_end_position,
            actual_minutes=(
                actual_minutes
            ),
            time_feeling=(
                time_feeling
            ),
            memo=memo,
        )

        with study_result_transaction(self._db_path, participant_id, now) as connection:
            assert_plan_snapshot(connection, participant_id, expected_snapshot)
            if expected_planning_data_version is not None:
                participant = connection.execute(
                    "SELECT planning_data_version FROM participants WHERE id = ?", (participant_id,)
                ).fetchone()
                if participant is None or participant["planning_data_version"] != expected_planning_data_version:
                    raise PlanningDataChangedError("Study settings changed before theme result save")
            self._assert_result_current(
                connection,
                previous,
            )
            self._cancel_remaining_after_correction(connection, previous, updated, now=now)
            reopened = status != StudyResultStatus.COMPLETED and connection.execute(
                """UPDATE study_targets SET completed_at = NULL, completed_plan_item_id = NULL, updated_at = ?
                   WHERE participant_id = ? AND id = ? AND completed_plan_item_id = ?""",
                (to_db_utc(now), participant_id, previous.study_target_id, previous.plan_item_id),
            ).rowcount
            if reopened or independent_material:
                self._increment_version(connection, participant_id=participant_id)
            if status != StudyResultStatus.COMPLETED:
                connection.execute(
                    """UPDATE plan_items SET is_cancelled = 1, cancelled_at = ?
                       WHERE continued_from_plan_item_id = ? AND is_cancelled = 0
                         AND NOT EXISTS (SELECT 1 FROM study_results WHERE plan_item_id = plan_items.id)
                         AND (start_at > ? OR study_date > ?)""",
                    (to_db_utc(now), previous.plan_item_id, to_db_utc(now), to_jst(now).date().isoformat()),
                )

            self._insert_revision(
                connection,
                previous=previous,
                updated=updated,
                now=now,
            )

            connection.execute(
                """
                UPDATE study_results
                SET
                    status = ?,
                    actual_end_position = ?,
                    actual_minutes = ?,
                    time_feeling = ?,
                    memo = ?,
                    updated_at = ?
                WHERE participant_id = ?
                  AND id = ?
                """,
                (
                    status.value,
                    actual_end_position,
                    actual_minutes,
                    time_feeling,
                    memo,
                    to_db_utc(
                        now
                    ),
                    participant_id,
                    previous.id,
                ),
            )

            if retract:
                self._withdraw_result(connection, previous, now)
            if retract or (previous.status, previous.actual_end_position) != (status, actual_end_position):
                self._invalidate_future_session_plans(
                    connection, participant_id, previous.study_target_id, now,
                    standalone=independent_material, version_already_changed=bool(reopened or independent_material),
                )

        return updated

    def correct_material_result_atomic(
        self,
        *,
        participant_id: str,
        plan_item: PlanItem,
        previous: StudyResult,
        status: StudyResultStatus,
        actual_end_position: int | None,
        new_next_position: int,
        expected_old_next_position: int,
        expected_planning_data_version: int,
        sync_decisions: tuple[
            ProgressSyncDecision,
            ...,
        ],
        now: datetime,
        retract: bool = False,
    ) -> StudyResult:
        updated = StudyResult(
            id=previous.id,
            participant_id=(
                previous.participant_id
            ),
            plan_item_id=(
                previous.plan_item_id
            ),
            study_target_id=(
                previous.study_target_id
            ),
            status=status,
            actual_end_position=(
                actual_end_position
            ),
            actual_minutes=None,
            time_feeling=None,
            memo=None,
        )

        with study_result_transaction(self._db_path, participant_id, now) as connection:
            self._assert_material_write_state(
                connection,
                participant_id=(
                    participant_id
                ),
                plan_item=plan_item,
                expected_old_next_position=(
                    expected_old_next_position
                ),
                expected_planning_data_version=(
                    expected_planning_data_version
                ),
                allow_cleared=True,
            )

            self._assert_result_current(
                connection,
                previous,
            )
            changed_plans = self._cancel_remaining_after_correction(
                connection, previous, updated, now=now,
            )

            self._insert_revision(
                connection,
                previous=previous,
                updated=updated,
                now=now,
            )

            connection.execute(
                """
                UPDATE study_results
                SET
                    status = ?,
                    actual_end_position = ?,
                    actual_minutes = NULL,
                    time_feeling = NULL,
                    memo = NULL,
                    updated_at = ?
                WHERE participant_id = ?
                  AND id = ?
                """,
                (
                    status.value,
                    actual_end_position,
                    to_db_utc(
                        now
                    ),
                    participant_id,
                    previous.id,
                ),
            )

            new_version = (
                expected_planning_data_version
                + 1
            )

            self._update_material_progress(
                connection,
                participant_id=(
                    participant_id
                ),
                study_target_id=(
                    plan_item.study_target_id
                ),
                new_next_position=(
                    new_next_position
                ),
                now=now,
            )

            self._increment_version(
                connection,
                participant_id=(
                    participant_id
                ),
            )

            self._apply_sync_decisions(
                connection,
                participant_id=(
                    participant_id
                ),
                decisions=(
                    tuple(decision for decision in sync_decisions if decision.plan_id not in changed_plans)
                ),
                old_version=(
                    expected_planning_data_version
                ),
                new_version=new_version,
                now=now,
            )

            if retract:
                self._withdraw_result(connection, previous, now)

        return updated

    @classmethod
    def _withdraw_result(cls, connection, previous, now):
        revisions = [dict(row) for row in connection.execute(
            """SELECT revised_at, old_snapshot_json, new_snapshot_json
               FROM study_result_revisions WHERE study_result_id = ? ORDER BY id""",
            (previous.id,),
        )]
        connection.execute(
            """INSERT INTO withdrawn_study_results (participant_id, withdrawn_at, result_json, revisions_json)
               VALUES (?, ?, ?, ?)""",
            (previous.participant_id, to_db_utc(now), cls._result_snapshot_json(previous),
             json.dumps(revisions, ensure_ascii=False)),
        )
        connection.execute("DELETE FROM study_results WHERE participant_id = ? AND id = ?",
                           (previous.participant_id, previous.id))

    def transfer_options(self, previous: StudyResult, source: PlanItem, now: datetime) -> list[PlanItem]:
        connection = connect(self._db_path)
        try:
            return self._transfer_options(connection, previous, source, now)
        finally:
            connection.close()

    def _transfer_options(self, connection, previous, source, now):
        if previous.status == StudyResultStatus.NOT_DONE or connection.execute(
            """SELECT 1 FROM plan_items WHERE is_cancelled = 0
               AND (carried_from_plan_item_id = ? OR continued_from_plan_item_id = ?)""",
            (source.id, source.id),
        ).fetchone():
            return []
        rows = connection.execute(
            """SELECT pi.* FROM plan_items pi
               JOIN plans p ON p.id = pi.plan_id
               JOIN study_targets st ON st.id = pi.study_target_id AND st.participant_id = p.participant_id
               WHERE p.participant_id = ? AND pi.is_cancelled = 0 AND pi.id != ?
                 AND (pi.end_at <= ? OR pi.study_date <= ?)
                 AND NOT EXISTS (SELECT 1 FROM study_results sr WHERE sr.plan_item_id = pi.id)
                 AND (st.archived_at IS NULL OR pi.study_target_id = ?)
                 AND ((? IS NULL AND pi.range_start IS NULL AND st.kind = 'THEME'
                       AND (? IS NOT NULL OR NOT EXISTS (
                           SELECT 1 FROM goals g WHERE g.study_target_id = st.id
                             AND g.archived_at IS NULL AND g.target_minutes IS NOT NULL)))
                      OR (pi.study_target_id = ? AND pi.range_start = ? AND pi.range_end = ? AND pi.study_cycle IS ?))
               ORDER BY COALESCE(pi.study_date, pi.start_at) DESC, pi.id DESC""",
            (previous.participant_id, source.id, to_db_utc(now), to_jst(now).date().isoformat(),
             source.study_target_id, source.range_start, previous.actual_minutes,
             source.study_target_id, source.range_start, source.range_end, source.study_cycle),
        )
        return [self._row_to_plan_item(row) for row in rows]

    def transfer_result(self, *, participant_id: str, previous: StudyResult, source: PlanItem,
                        destination: PlanItem, now: datetime) -> StudyResult:
        if previous.participant_id != participant_id or previous.plan_item_id != source.id:
            raise DomainValidationError("The record does not belong to the selected source")
        with study_result_transaction(self._db_path, participant_id, now) as connection:
            self._assert_result_current(connection, previous)
            self._assert_plan_item_owned(connection, participant_id=participant_id, plan_item_id=source.id,
                                         allow_cleared=True)
            current_source = connection.execute("SELECT * FROM plan_items WHERE id = ?", (source.id,)).fetchone()
            if current_source is None or self._row_to_plan_item(current_source) != source or destination not in (
                self._transfer_options(connection, previous, source, now)
            ):
                raise DomainValidationError("The selected schedule has changed")
            updated = replace(previous, plan_item_id=destination.id, study_target_id=destination.study_target_id)
            self._insert_revision(connection, previous=previous, updated=updated, now=now)
            connection.execute(
                """UPDATE study_results SET plan_item_id = ?, study_target_id = ?, updated_at = ?
                   WHERE id = ? AND participant_id = ?""",
                (destination.id, destination.study_target_id, to_db_utc(now), previous.id, participant_id),
            )
            if source.study_target_id == destination.study_target_id:
                connection.execute(
                    """UPDATE study_targets SET completed_plan_item_id = ?
                       WHERE participant_id = ? AND id = ? AND completed_plan_item_id = ?""",
                    (destination.id, participant_id, source.study_target_id, source.id),
                )
            else:
                connection.execute(
                    """UPDATE study_targets SET completed_at = NULL, completed_plan_item_id = NULL
                       WHERE participant_id = ? AND id = ? AND completed_plan_item_id = ?""",
                    (participant_id, source.study_target_id, source.id),
                )
            self._increment_version(connection, participant_id=participant_id)
            for target_id in {source.study_target_id, destination.study_target_id}:
                self._invalidate_future_session_plans(connection, participant_id, target_id, now,
                                                      version_already_changed=True)
        return updated

    def is_independent_material(self, result: StudyResult) -> bool:
        connection = connect(self._db_path)
        try:
            return connection.execute(
                """SELECT 1 FROM independent_material_results ir JOIN study_results sr ON sr.id = ir.study_result_id
                   WHERE ir.study_result_id = ? AND sr.participant_id = ?""",
                (result.id, result.participant_id),
            ).fetchone() is not None
        finally:
            connection.close()

    @classmethod
    def _invalidate_future_session_plans(cls, connection, participant_id, target_id, now, *,
                                         standalone=False, version_already_changed=False):
        """Keep saved history and stop future allocations based on changed progress."""
        changed = connection.execute(
            """UPDATE plans SET cleared_at = ? WHERE participant_id = ? AND cleared_at IS NULL AND effective_from > ?
                 AND EXISTS (SELECT 1 FROM plan_items pi JOIN study_targets st ON st.id = pi.study_target_id
                             WHERE pi.plan_id = plans.id AND pi.study_target_id = ? AND pi.is_cancelled = 0
                               AND (? OR pi.study_cycle IS NOT NULL
                                    OR (st.kind = 'THEME' AND st.study_cadence IS NOT NULL)))""",
            (to_db_utc(now), participant_id, to_db_utc(now), target_id, int(standalone)),
        ).rowcount
        if changed and not version_already_changed:
            cls._increment_version(connection, participant_id=participant_id)

    @staticmethod
    def _assert_unrecorded(
        connection: sqlite3.Connection, participant_id: str, item_ids: tuple[int, ...],
    ) -> None:
        placeholders = ", ".join("?" for _ in item_ids)
        existing = connection.execute(
            f"""SELECT 1 FROM study_results
                WHERE participant_id = ? AND plan_item_id IN ({placeholders}) LIMIT 1""",
            (participant_id, *item_ids),
        ).fetchone()
        if existing is not None:
            raise StudyResultAlreadyExistsError("StudyResult already exists")

    @staticmethod
    def _cancel_remaining_after_correction(
        connection: sqlite3.Connection,
        previous: StudyResult,
        updated: StudyResult,
        *,
        now: datetime,
    ) -> set[int]:
        if (previous.status, previous.actual_end_position, previous.actual_minutes) == (
            updated.status, updated.actual_end_position, updated.actual_minutes,
        ):
            return set()
        items = connection.execute(
            """
            SELECT pi.id, pi.plan_id, sr.id AS result_id
            FROM plan_items AS pi
            JOIN plans AS p ON p.id = pi.plan_id
            LEFT JOIN study_results AS sr ON sr.plan_item_id = pi.id
            WHERE p.participant_id = ? AND pi.carried_from_plan_item_id = ?
              AND pi.origin = 'USER_CREATED' AND pi.is_cancelled = 0
            """,
            (previous.participant_id, previous.plan_item_id),
        ).fetchall()
        if any(item["result_id"] is not None for item in items):
            raise StudyResultCorrectionLockedError("A result already exists for the scheduled remainder")
        connection.executemany(
            "UPDATE plan_items SET is_cancelled = 1, cancelled_at = ? WHERE id = ?",
            [(to_db_utc(now), item["id"]) for item in items],
        )
        return {int(item["plan_id"]) for item in items}

    @staticmethod
    def _assert_plan_item_owned(
        connection: sqlite3.Connection,
        *,
        participant_id: str,
        plan_item_id: int,
        allow_cleared: bool = False,
    ) -> None:
        row = connection.execute(
            """
            SELECT 1
            FROM plan_items AS pi
            JOIN plans AS p
              ON p.id = pi.plan_id
            WHERE p.participant_id = ?
              AND pi.id = ?
              AND (? OR p.cleared_at IS NULL)
            """,
            (
                participant_id,
                plan_item_id,
                allow_cleared,
            ),
        ).fetchone()

        if row is None:
            raise DomainValidationError(
                "PlanItem not found"
            )

    @staticmethod
    def _assert_material_write_state(
        connection: sqlite3.Connection,
        *,
        participant_id: str,
        plan_item: PlanItem,
        expected_old_next_position: int,
        expected_planning_data_version: int,
        allow_cleared: bool = False,
    ) -> None:
        participant = connection.execute(
            """
            SELECT planning_data_version
            FROM participants
            WHERE id = ?
            """,
            (
                participant_id,
            ),
        ).fetchone()

        if participant is None:
            raise DomainValidationError(
                "participant not found"
            )

        if (
            int(
                participant[
                    "planning_data_version"
                ]
            )
            != expected_planning_data_version
        ):
            raise PlanningDataChangedError(
                "planning_data_version changed "
                "before StudyResult save"
            )

        target = connection.execute(
            """
            SELECT next_position
            FROM study_targets
            WHERE participant_id = ?
              AND id = ?
            """,
            (
                participant_id,
                plan_item.study_target_id,
            ),
        ).fetchone()

        if target is None:
            raise DomainValidationError(
                "StudyTarget not found"
            )

        if (
            target["next_position"]
            != expected_old_next_position
        ):
            raise PlanningDataChangedError(
                "Material next_position changed "
                "before StudyResult save"
            )

        StudyResultRepository._assert_plan_item_owned(
            connection,
            participant_id=(
                participant_id
            ),
            plan_item_id=(
                plan_item.id
            ),
            allow_cleared=allow_cleared,
        )

    @staticmethod
    def _update_material_progress(
        connection: sqlite3.Connection,
        *,
        participant_id: str,
        study_target_id: int,
        new_next_position: int,
        now: datetime,
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE study_targets
            SET
                next_position = ?,
                updated_at = ?
            WHERE participant_id = ?
              AND id = ?
              AND kind = 'MATERIAL'
            """,
            (
                new_next_position,
                to_db_utc(
                    now
                ),
                participant_id,
                study_target_id,
            ),
        )

        if cursor.rowcount != 1:
            raise DomainValidationError(
                "Material StudyTarget not found"
            )

    @staticmethod
    def _increment_version(
        connection: sqlite3.Connection,
        *,
        participant_id: str,
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE participants
            SET planning_data_version =
                planning_data_version + 1
            WHERE id = ?
            """,
            (
                participant_id,
            ),
        )

        if cursor.rowcount != 1:
            raise DomainValidationError(
                "participant not found"
            )

    def _apply_sync_decisions(
        self,
        connection: sqlite3.Connection,
        *,
        participant_id: str,
        decisions: tuple[
            ProgressSyncDecision,
            ...,
        ],
        old_version: int,
        new_version: int,
        now: datetime,
    ) -> None:
        for decision in decisions:
            if not decision.syncable:
                # 何も変更しない。
                #
                # Plan.source versionが古いままなので
                # OUTDATEDになる。
                continue

            for update in (
                decision.item_updates
            ):
                current = connection.execute(
                    """
                    SELECT
                        range_start,
                        range_end,
                        origin
                    FROM plan_items
                    WHERE id = ?
                      AND plan_id = ?
                    """,
                    (
                        update.previous.id,
                        decision.plan_id,
                    ),
                ).fetchone()

                if current is None:
                    raise PlanningDataChangedError(
                        "PlanItem changed before "
                        "PROGRESS_SYNC"
                    )

                if (
                    current["range_start"]
                    != update.previous.range_start
                    or current["range_end"]
                    != update.previous.range_end
                    or current["origin"]
                    != update.previous.origin.value
                ):
                    raise PlanningDataChangedError(
                        "PlanItem changed before "
                        "PROGRESS_SYNC"
                    )

                cursor = connection.execute(
                    """
                    UPDATE plan_items
                    SET range_start = ?
                    WHERE id = ?
                      AND plan_id = ?
                    """,
                    (
                        update.updated.range_start,
                        update.updated.id,
                        decision.plan_id,
                    ),
                )

                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "failed to PROGRESS_SYNC "
                        "PlanItem"
                    )

                connection.execute(
                    """
                    INSERT INTO plan_item_adjustments (
                        plan_item_id,
                        adjustment_type,
                        created_at,
                        old_snapshot_json,
                        new_snapshot_json
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        update.updated.id,
                        ADJUSTMENT_PROGRESS_SYNC,
                        to_db_utc(
                            now
                        ),
                        self._plan_item_snapshot(
                            update.previous
                        ),
                        self._plan_item_snapshot(
                            update.updated
                        ),
                    ),
                )

            cursor = connection.execute(
                """
                UPDATE plans
                SET source_planning_data_version = ?
                WHERE participant_id = ?
                  AND id = ?
                  AND source_planning_data_version = ?
                  AND cleared_at IS NULL
                """,
                (
                    new_version,
                    participant_id,
                    decision.plan_id,
                    old_version,
                ),
            )

            if cursor.rowcount != 1:
                raise PlanningDataChangedError(
                    "Plan changed before "
                    "PROGRESS_SYNC"
                )

    @staticmethod
    def _assert_result_current(
        connection: sqlite3.Connection,
        previous: StudyResult,
    ) -> None:
        row = connection.execute(
            """
            SELECT
                participant_id,
                plan_item_id,
                study_target_id,
                status,
                actual_end_position,
                actual_minutes,
                time_feeling,
                memo
            FROM study_results
            WHERE id = ?
              AND participant_id = ?
            """,
            (
                previous.id,
                previous.participant_id,
            ),
        ).fetchone()

        if row is None:
            raise StudyResultNotFoundError(
                "StudyResult not found"
            )

        current = (
            StudyResultRepository
            ._row_to_result(
                row,
                result_id=(
                    previous.id
                ),
            )
        )

        if (
            StudyResultRepository
            ._result_snapshot_dict(
                current
            )
            != StudyResultRepository
            ._result_snapshot_dict(
                previous
            )
        ):
            raise PlanningDataChangedError(
                "StudyResult changed "
                "before correction"
            )

    @staticmethod
    def _insert_revision(
        connection: sqlite3.Connection,
        *,
        previous: StudyResult,
        updated: StudyResult,
        now: datetime,
    ) -> None:
        connection.execute(
            """
            INSERT INTO study_result_revisions (
                study_result_id,
                revised_at,
                old_snapshot_json,
                new_snapshot_json
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                previous.id,
                to_db_utc(
                    now
                ),
                StudyResultRepository
                ._result_snapshot_json(
                    previous
                ),
                StudyResultRepository
                ._result_snapshot_json(
                    updated
                ),
            ),
        )

    # =====================================================
    # Snapshot / row conversion
    # =====================================================

    @staticmethod
    def _row_to_result(
        row: sqlite3.Row,
        *,
        result_id: int | None = None,
    ) -> StudyResult:
        return StudyResult(
            id=(
                result_id
                if result_id is not None
                else int(
                    row["id"]
                )
            ),
            participant_id=str(
                row["participant_id"]
            ),
            plan_item_id=int(
                row["plan_item_id"]
            ),
            study_target_id=int(
                row[
                    "study_target_id"
                ]
            ),
            status=StudyResultStatus(
                row["status"]
            ),
            actual_end_position=(
                int(
                    row[
                        "actual_end_position"
                    ]
                )
                if (
                    row[
                        "actual_end_position"
                    ]
                    is not None
                )
                else None
            ),
            actual_minutes=(
                int(
                    row[
                        "actual_minutes"
                    ]
                )
                if (
                    row[
                        "actual_minutes"
                    ]
                    is not None
                )
                else None
            ),
            time_feeling=(
                row["time_feeling"]
            ),
            memo=row["memo"],
        )

    @staticmethod
    def _row_to_plan_item(
        row: sqlite3.Row,
    ) -> PlanItem:
        return PlanItem(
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
            planned_minutes=int(
                row[
                    "planned_minutes"
                ]
            ),
            range_start=(
                int(
                    row["range_start"]
                )
                if (
                    row["range_start"]
                    is not None
                )
                else None
            ),
            range_end=(
                int(
                    row["range_end"]
                )
                if (
                    row["range_end"]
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
            study_cycle=row["study_cycle"] if "study_cycle" in row.keys() else None,
            is_cancelled=bool(
                row["is_cancelled"]
            ),
            cancelled_at=(
                from_db_utc(
                    row["cancelled_at"]
                )
                if (
                    row["cancelled_at"]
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

    @staticmethod
    def _row_to_plan(
        row: sqlite3.Row,
    ) -> Plan:
        return Plan(
            id=int(
                row["id"]
            ),
            participant_id=str(
                row[
                    "participant_id"
                ]
            ),
            version_no=int(
                row["version_no"]
            ),
            created_at=from_db_utc(
                row["created_at"]
            ),
            effective_from=from_db_utc(
                row["effective_from"]
            ),
            horizon_end=from_db_utc(
                row["horizon_end"]
            ),
            source_planning_data_version=int(
                row[
                    "source_planning_data_version"
                ]
            ),
            time_mode=PlanningTimeMode(row["planning_time_mode"]),
            daily_target_minutes=row["daily_target_minutes"],
            weekend_target_minutes=row["weekend_target_minutes"],
        )

    @staticmethod
    def _result_snapshot_dict(
        result: StudyResult,
    ) -> dict:
        return {
            "id": result.id,
            "participant_id": (
                result.participant_id
            ),
            "plan_item_id": (
                result.plan_item_id
            ),
            "study_target_id": (
                result.study_target_id
            ),
            "status": (
                result.status.value
            ),
            "actual_end_position": (
                result.actual_end_position
            ),
            "actual_minutes": (
                result.actual_minutes
            ),
            "time_feeling": (
                result.time_feeling
            ),
            "memo": result.memo,
        }

    @classmethod
    def _result_snapshot_json(
        cls,
        result: StudyResult,
    ) -> str:
        return json.dumps(
            cls._result_snapshot_dict(
                result
            ),
            ensure_ascii=False,
            sort_keys=True,
            separators=(
                ",",
                ":",
            ),
        )

    @staticmethod
    def _plan_item_snapshot(
        item: PlanItem,
    ) -> str:
        return json.dumps(
            {
                "id": item.id,
                "plan_id": item.plan_id,
                "study_target_id": (
                    item.study_target_id
                ),
                "start_at": to_db_utc(
                    item.start_at
                ) if item.start_at is not None else None,
                "end_at": to_db_utc(
                    item.end_at
                ) if item.end_at is not None else None,
                "study_date": item.study_date.isoformat() if item.study_date is not None else None,
                "sequence_in_day": item.sequence_in_day,
                "origin": (
                    item.origin.value
                ),
                "is_cancelled": (
                    item.is_cancelled
                ),
                "cancelled_at": (
                    to_db_utc(
                        item.cancelled_at
                    )
                    if (
                        item.cancelled_at
                        is not None
                    )
                    else None
                ),
                "carried_from_plan_item_id": (
                    item
                    .carried_from_plan_item_id
                ),
                "planned_minutes": (
                    item.planned_minutes
                ),
                "range_start": (
                    item.range_start
                ),
                "range_end": (
                    item.range_end
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(
                ",",
                ":",
            ),
        )

    def sum_theme_actual_minutes_by_target(
        self,
        *,
        participant_id: str,
    ) -> dict[int, int]:
        """
        Theme StudyTargetごとの
        actual_minutes累計を返す。

        StudyResult correctionでは
        study_results本体が現在値へ更新されるため、
        revision historyは合計しない。
        """

        connection = connect(
            self._db_path
        )

        try:
            rows = connection.execute(
                """
                SELECT
                    sr.study_target_id,
                    COALESCE(
                        SUM(sr.actual_minutes),
                        0
                    ) AS total_minutes
                FROM study_results AS sr
                JOIN study_targets AS st
                ON st.id = sr.study_target_id
                AND st.participant_id =
                    sr.participant_id
                WHERE sr.participant_id = ?
                AND st.kind = 'THEME'
                AND sr.actual_minutes IS NOT NULL
                GROUP BY sr.study_target_id
                """,
                (
                    participant_id,
                ),
            ).fetchall()

            return {
                int(
                    row[
                        "study_target_id"
                    ]
                ):
                int(
                    row[
                        "total_minutes"
                    ]
                )

                for row in rows
            }

        finally:
            connection.close()
