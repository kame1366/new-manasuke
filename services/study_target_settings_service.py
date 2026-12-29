
from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from db.connection import connect, transaction
from domain.enums import StudyTargetKind, UnitType
from domain.models import (
    DEFAULT_ESTIMATED_MINUTES_PER_UNIT,
    LearningPolicy,
    StudyTarget,
    StudyTargetRange,
)
from domain.study_cadence import StudyCadence, StudyPattern
from domain.time_rules import UTC, to_db_utc, to_jst
from repositories.learning_policy_repository import (
    LearningPolicyRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from repositories.participant_repository import ParticipantRepository


class StudyTargetSettingsConflictError(RuntimeError):
    pass


class StudyTargetSettingsService:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._targets = StudyTargetRepository(db_path)
        self._policies = LearningPolicyRepository(db_path)

    @staticmethod
    def _validate(
        target: StudyTarget,
        policy: LearningPolicy,
    ) -> None:
        if target.id != 0 or policy.study_target_id != 0:
            raise ValueError(
                "新規登録用のIDには0を指定してください。"
            )

        if not target.participant_id.strip():
            raise ValueError("参加者IDが不正です。")
        if target.cadence and target.cadence.pattern == StudyPattern.UNCONFIRMED:
            raise ValueError("取り組み方を選んでください。")

        if len(target.title.strip()) > 200:
            raise ValueError("学習タスク名は200文字以内です。")

        if target.kind == StudyTargetKind.MATERIAL:
            if not target.ranges:
                raise ValueError(
                    "教材には学習範囲が必要です。"
                )

            if target.next_position is None:
                raise ValueError(
                    "教材の現在位置を指定してください。"
                )

            estimate = target.estimated_minutes_per_unit
            if (
                estimate is None
                or not math.isfinite(estimate)
                or estimate <= 0
            ):
                raise ValueError(
                    "1単位の予想時間は正の数にしてください。"
                )

            ordered_ranges = sorted(target.ranges, key=lambda item: item.sequence_no)
            StudyTargetSettingsService._validate_ranges(ordered_ranges)

            if not any(
                item.start_position
                <= target.next_position
                <= item.end_position
                for item in ordered_ranges
            ):
                raise ValueError(
                    "現在位置は登録した学習範囲内に"
                    "指定してください。"
                )

        else:
            if (
                target.unit_type is not None
                or target.next_position is not None
                or target.estimated_minutes_per_unit is not None
                or target.ranges
            ):
                raise ValueError(
                    "テーマに教材用の進捗情報は"
                    "設定できません。"
                )

    @staticmethod
    def _validate_ranges(ranges: list[StudyTargetRange]) -> None:
        if not ranges or [r.sequence_no for r in ranges] != list(range(len(ranges))):
            raise ValueError("勉強する範囲を入力してください。")
        previous_end = 0
        for item in ranges:
            if item.start_position < 1:
                raise ValueError("勉強する範囲は1以上で指定してください。")
            if item.start_position <= previous_end:
                raise ValueError("範囲は重ならないよう、小さい番号から順に指定してください。")
            previous_end = item.end_position

    @staticmethod
    def _range_is_unused(connection, participant_id: str, target_id: int) -> bool:
        row = connection.execute(
            """SELECT next_position, (SELECT MIN(start_position) FROM study_target_ranges WHERE study_target_id = t.id)
               AS first_position,
               EXISTS(SELECT 1 FROM plan_items WHERE study_target_id = t.id)
               OR EXISTS(SELECT 1 FROM study_results WHERE study_target_id = t.id)
               OR EXISTS(SELECT 1 FROM goals WHERE study_target_id = t.id) AS used
               FROM study_targets t WHERE participant_id = ? AND id = ? AND kind = 'MATERIAL'""",
            (participant_id, target_id),
        ).fetchone()
        return bool(row and not row["used"] and row["next_position"] == row["first_position"])

    def can_edit_ranges(self, participant_id: str, target_id: int) -> bool:
        connection = connect(self._db_path)
        try:
            return self._range_is_unused(connection, participant_id, target_id)
        finally:
            connection.close()

    def create_with_policy(
        self,
        *,
        target: StudyTarget,
        policy: LearningPolicy,
        expected_version: int,
    ) -> int:
        return self.create_batch([(target, policy)], expected_version=expected_version)[0]

    def create_batch(
        self, entries: list[tuple[StudyTarget, LearningPolicy]], *, expected_version: int,
    ) -> list[int]:
        participant_id = entries[0][0].participant_id if entries else None
        if participant_id is None:
            raise ValueError("追加する学習内容を選んでください。")
        for target, policy in entries:
            self._validate(target, policy)
            if target.participant_id != participant_id:
                raise ValueError("学習内容の参加者が一致しません。")
        if expected_version < 0:
            raise ValueError("設定バージョンが不正です。")

        with transaction(self._db_path) as connection:
            # Compare-and-swap:
            # バージョン確認と更新を原子的に実行する
            cursor = connection.execute(
                """
                UPDATE participants
                SET planning_data_version =
                    planning_data_version + 1
                WHERE id = ?
                  AND planning_data_version = ?
                """,
                (
                    participant_id,
                    expected_version,
                ),
            )

            if cursor.rowcount != 1:
                raise StudyTargetSettingsConflictError(
                    "別の操作で学習設定が変更されました。"
                    "最新の設定を読み込んでください。"
                )

            ids = []
            for target, policy in entries:
                target_id = self._targets.insert(connection, participant_id, target)
                self._policies.insert(connection, participant_id, replace(policy, study_target_id=target_id))
                ids.append(target_id)
        return ids

    
    def update_settings(
        self,
        *,
        participant_id: str,
        study_target_id: int,
        title: str,
        note: str | None,
        deadline_date: date | None,
        estimated_minutes_per_unit: float | None,
        policy: LearningPolicy,
        expected_version: int,
        continue_after_time_goal: bool | None = None,
        use_auto_estimate: bool | None = None,
        range_update: tuple[UnitType, list[StudyTargetRange]] | None = None,
        cadence: StudyCadence | None = None,
    ) -> None:
        """学習タスクの基本情報と学習方針を一括更新する。"""

        normalized_title = title.strip()
        normalized_note = (note or "").strip() or None

        if not normalized_title:
            raise ValueError("学習タスク名を入力してください。")

        if len(normalized_title) > 200:
            raise ValueError(
                "学習タスク名は200文字以内にしてください。"
            )

        if (
            policy.study_target_id != study_target_id
        ):
            raise ValueError(
                "学習方針と学習タスクのIDが一致しません。"
            )

        if expected_version < 0:
            raise ValueError(
                "設定バージョンが不正です。"
            )

        with transaction(self._db_path, immediate=True) as connection:
            version_row = connection.execute(
                "SELECT planning_data_version FROM participants WHERE id = ?", (participant_id,),
            ).fetchone()
            if version_row is None or version_row[0] != expected_version:
                raise StudyTargetSettingsConflictError(
                    "別の操作で学習設定が更新されました。"
                    "最新の設定を読み込み直してください。"
                )

            row = connection.execute(
                """
                SELECT *
                FROM study_targets
                WHERE id = ?
                  AND participant_id = ?
                """,
                (study_target_id, participant_id),
            ).fetchone()

            if row is None:
                raise ValueError(
                    "編集対象の学習タスクが見つかりません。"
                )

            kind = StudyTargetKind(row["kind"])
            if cadence and cadence.pattern == StudyPattern.UNCONFIRMED:
                raise ValueError("取り組み方を選んでください。")
            saved_cadence = StudyCadence.from_storage(row["study_cadence"])
            cadence = cadence or saved_cadence
            continuation = bool(row["continue_after_time_goal"])
            if continue_after_time_goal is not None:
                if continue_after_time_goal and kind != StudyTargetKind.THEME:
                    raise ValueError("「継続的に学習する」はテーマに設定できます。")
                continuation = continue_after_time_goal

            auto_estimate = bool(row["use_auto_estimate"]) if use_auto_estimate is None else use_auto_estimate
            if range_update is not None:
                unit, ranges = range_update
                self._validate_ranges(ranges)
                if not self._range_is_unused(connection, participant_id, study_target_id):
                    raise ValueError("この範囲は計画・記録・目標で使われています。別の範囲は学習内容として追加してください。")
                connection.execute(
                    "UPDATE study_targets SET unit_type = ?, next_position = ? WHERE id = ? AND participant_id = ?",
                    (unit.value, ranges[0].start_position, study_target_id, participant_id),
                )
                connection.execute("DELETE FROM study_target_ranges WHERE study_target_id = ?", (study_target_id,))
                self._targets.insert_ranges(connection, study_target_id, ranges)

            if kind == StudyTargetKind.MATERIAL:
                estimate = DEFAULT_ESTIMATED_MINUTES_PER_UNIT if auto_estimate else estimated_minutes_per_unit

                if (
                    estimate is None
                    or not math.isfinite(estimate)
                    or estimate <= 0
                ):
                    raise ValueError(
                        "1単位の予想所要時間は"
                        "正の数で指定してください。"
                    )
            else:
                if estimated_minutes_per_unit is not None or auto_estimate:
                    raise ValueError(
                        "THEMEには単位あたりの時間を"
                        "設定できません。"
                    )
                estimate = None

            existing_policy = connection.execute(
                "SELECT * FROM learning_policies WHERE participant_id = ? AND study_target_id = ?",
                (participant_id, study_target_id),
            ).fetchone()
            previous_policy = (
                self._policies._row_to_model(existing_policy) if existing_policy else
                LearningPolicy.default_for_target(self._targets._row_to_model(row, [], {}))
            )
            # Names and notes are display fields. Purpose and priority influence allocation.
            deadline_text = deadline_date.isoformat() if deadline_date else None
            affects_plan = range_update is not None or (
                deadline_text, estimate, auto_estimate, continuation, cadence, policy,
            ) != (
                row["deadline_date"], row["estimated_minutes_per_unit"], bool(row["use_auto_estimate"]),
                bool(row["continue_after_time_goal"]), saved_cadence, previous_policy,
            )
            if affects_plan:
                ParticipantRepository.increment_planning_data_version(connection, participant_id)

            now_text = to_db_utc(datetime.now(UTC))

            cursor = connection.execute(
                """
                UPDATE study_targets
                SET title = ?,
                    note = ?,
                    deadline_date = ?,
                    estimated_minutes_per_unit = ?,
                    use_auto_estimate = ?,
                    continue_after_time_goal = ?,
                    study_cadence = ?,
                    completed_at = CASE WHEN ? THEN NULL ELSE completed_at END,
                    updated_at = ?
                WHERE id = ?
                  AND participant_id = ?
                """,
                (
                    normalized_title,
                    normalized_note,
                    deadline_text,
                    estimate,
                    int(auto_estimate),
                    int(continuation),
                    cadence.to_storage() if cadence else None,
                    cadence is not None and cadence.pattern == StudyPattern.REPEAT,
                    now_text,
                    study_target_id,
                    participant_id,
                ),
            )

            if cursor.rowcount != 1:
                raise ValueError(
                    "学習タスクの更新に失敗しました。"
                )

            if existing_policy is None or policy != previous_policy:
                self._policies.upsert(connection, participant_id, policy)

    def confirm_cadences(self, participant_id: str, cadences: dict[int, StudyCadence], *,
                         expected_version: int) -> None:
        if not cadences or any(c.pattern == StudyPattern.UNCONFIRMED for c in cadences.values()):
            raise ValueError("取り組み方を選んでください。")
        with transaction(self._db_path, immediate=True) as connection:
            version = connection.execute(
                "SELECT planning_data_version FROM participants WHERE id = ?", (participant_id,),
            ).fetchone()
            if version is None or version[0] != expected_version:
                raise StudyTargetSettingsConflictError("学習内容を読み込み直してください。")
            for target_id, cadence in cadences.items():
                updated = connection.execute(
                    """UPDATE study_targets SET study_cadence = ?, updated_at = ?
                       WHERE participant_id = ? AND id = ? AND archived_at IS NULL
                         AND json_extract(study_cadence, '$.pattern') = 'unconfirmed'""",
                    (cadence.to_storage(), to_db_utc(datetime.now(UTC)), participant_id, target_id),
                )
                if updated.rowcount != 1:
                    raise StudyTargetSettingsConflictError("学習内容を読み込み直してください。")
            ParticipantRepository.increment_planning_data_version(connection, participant_id)

    def pending_completion_items(self, participant_id: str, target_id: int, now: datetime) -> tuple[int, ...]:
        connection = connect(self._db_path)
        try:
            return self._pending_completion_items(connection, participant_id, target_id, now)
        finally:
            connection.close()

    @staticmethod
    def _pending_completion_items(connection, participant_id, target_id, now):
        return tuple(row[0] for row in connection.execute(
            """SELECT pi.id FROM plan_items pi
               JOIN plans p ON p.id = pi.plan_id
               WHERE p.participant_id = ? AND pi.study_target_id = ? AND p.cleared_at IS NULL
                 AND pi.is_cancelled = 0 AND p.horizon_end > ?
                 AND (pi.start_at >= ? OR pi.study_date >= ?)
                 AND NOT EXISTS (SELECT 1 FROM study_results sr WHERE sr.plan_item_id = pi.id)
                 AND (p.effective_from > ? OR p.version_no = (
                    SELECT MAX(current.version_no) FROM plans current
                    WHERE current.participant_id = p.participant_id
                      AND current.cleared_at IS NULL AND current.effective_from <= ?))
               ORDER BY pi.id""",
            (participant_id, target_id, to_db_utc(now), to_db_utc(now), to_jst(now).date().isoformat(),
             to_db_utc(now), to_db_utc(now)),
        ))

    def set_finished(self, participant_id: str, target_id: int, *, now: datetime,
                     expected_pending: tuple[int, ...], finished: bool, result_item_id: int | None = None) -> None:
        with transaction(self._db_path, immediate=True) as connection:
            row = connection.execute(
                """SELECT study_cadence, completed_at FROM study_targets
                   WHERE participant_id = ? AND id = ? AND kind = 'THEME' AND archived_at IS NULL""",
                (participant_id, target_id),
            ).fetchone()
            cadence = StudyCadence.from_storage(row["study_cadence"]) if row else None
            if not cadence or cadence.pattern != StudyPattern.FINISH:
                raise ValueError("この学習内容は完了に変更できません。")
            if bool(row["completed_at"]) == finished:
                return
            if finished:
                pending = self._pending_completion_items(connection, participant_id, target_id, now)
                if pending != expected_pending:
                    raise StudyTargetSettingsConflictError("予定が変わりました。予定を確認し直してください。")
                if result_item_id is not None and connection.execute(
                    """SELECT 1 FROM study_results WHERE participant_id = ? AND study_target_id = ?
                       AND plan_item_id = ? AND status = 'COMPLETED'""",
                    (participant_id, target_id, result_item_id),
                ).fetchone() is None:
                    raise StudyTargetSettingsConflictError("完了記録が変わりました。")
                connection.executemany(
                    "UPDATE plan_items SET is_cancelled = 1, cancelled_at = ? WHERE id = ?",
                    [(to_db_utc(now), item_id) for item_id in pending],
                )
            connection.execute(
                """UPDATE study_targets SET completed_at = ?, completed_plan_item_id = ?, updated_at = ?
                   WHERE participant_id = ? AND id = ?""",
                (to_db_utc(now) if finished else None, result_item_id if finished else None,
                 to_db_utc(now), participant_id, target_id),
            )
            ParticipantRepository.increment_planning_data_version(connection, participant_id)
