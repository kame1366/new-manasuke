from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path
from statistics import median

from db.connection import connect, transaction
from domain.enums import StudyTargetKind, UnitType
from domain.errors import DomainValidationError
from domain.models import (
    DEFAULT_ESTIMATED_MINUTES_PER_UNIT,
    StudyTarget,
    StudyTargetRange,
)
from domain.time_rules import UTC, from_db_utc, to_db_utc
from domain.study_cadence import StudyCadence
from repositories.participant_repository import (
    ParticipantRepository,
)


class StudyTargetRepository:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(db_path)

    def create(
        self,
        target: StudyTarget,
    ) -> int:
        """
        StudyTargetを新規作成する。

        Source Data変更なので、
        planning_data_versionも同一transaction内で更新する。
        """
        with transaction(self._db_path) as connection:
            study_target_id = self.insert(
                connection,
                target.participant_id,
                target,
            )

            ParticipantRepository.increment_planning_data_version(
                connection,
                target.participant_id,
            )

        return study_target_id

    def insert(
        self,
        connection: sqlite3.Connection,
        participant_id: str,
        target: StudyTarget,
    ) -> int:
        """
        既存transaction内でStudyTargetをINSERTする。

        import_participant等から利用するため、
        ここではcommitやplanning_data_version更新を行わない。
        """
        if target.participant_id != participant_id:
            raise DomainValidationError(
                "StudyTarget participant_id does not match "
                "the repository operation participant_id"
            )

        now_text = to_db_utc(
            datetime.now(UTC)
        )

        cursor = connection.execute(
            """
            INSERT INTO study_targets (
                participant_id,
                kind,
                title,
                unit_type,
                next_position,
                estimated_minutes_per_unit,
                note,
                deadline_date,
                continue_after_time_goal,
                use_auto_estimate,
                study_cadence,
                completed_at,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                participant_id,
                target.kind.value,
                target.title,
                (
                    target.unit_type.value
                    if target.unit_type is not None
                    else None
                ),
                target.next_position,
                target.estimated_minutes_per_unit,
                target.note,
                (
                    target.deadline_date.isoformat()
                    if target.deadline_date is not None
                    else None
                ),
                int(target.continue_after_time_goal),
                int(target.use_auto_estimate),
                target.cadence.to_storage() if target.cadence else None,
                to_db_utc(target.completed_at) if target.completed_at else None,
                now_text,
                now_text,
            ),
        )

        study_target_id = cursor.lastrowid

        if study_target_id is None:
            raise RuntimeError(
                "failed to obtain study_target_id"
            )

        self.insert_ranges(connection, study_target_id, target.ranges)
        return int(study_target_id)

    @staticmethod
    def insert_ranges(connection, study_target_id: int, ranges: list[StudyTargetRange]) -> None:
        connection.executemany(
            """INSERT INTO study_target_ranges (study_target_id, sequence_no, start_position, end_position)
               VALUES (?, ?, ?, ?)""",
            [(study_target_id, r.sequence_no, r.start_position, r.end_position)
             for r in sorted(ranges, key=lambda r: r.sequence_no)],
        )

    def get_by_id(
        self,
        participant_id: str,
        study_target_id: int,
    ) -> StudyTarget | None:
        connection = connect(self._db_path)

        try:
            row = connection.execute(
                """
                SELECT
                    id,
                    participant_id,
                    kind,
                    title,
                    unit_type,
                    next_position,
                    estimated_minutes_per_unit,
                    note,
                    deadline_date,
                    continue_after_time_goal,
                    use_auto_estimate,
                    study_cadence,
                    completed_at,
                    archived_at
                FROM study_targets
                WHERE participant_id = ?
                  AND id = ?
                """,
                (
                    participant_id,
                    study_target_id,
                ),
            ).fetchone()

            if row is None:
                return None

            ranges = self._load_ranges(
                connection,
                study_target_id,
            )

            return self._row_to_model(
                row,
                ranges,
                self._observed_estimates(connection, participant_id) if row["use_auto_estimate"] else {},
                self._independent_coverage(connection, participant_id, study_target_id).get(study_target_id, ()),
            )

        finally:
            connection.close()


    def list_by_participant(
        self,
        participant_id: str,
        *,
        include_archived: bool = True,
    ) -> list[StudyTarget]:
        connection = connect(self._db_path)

        try:
            rows = connection.execute(
                """
                SELECT
                    id,
                    participant_id,
                    kind,
                    title,
                    unit_type,
                    next_position,
                    estimated_minutes_per_unit,
                    note,
                    deadline_date,
                    continue_after_time_goal,
                    use_auto_estimate,
                    study_cadence,
                    completed_at,
                    archived_at
                FROM study_targets
                WHERE participant_id = ?
                  AND (
                      ? = 1
                      OR archived_at IS NULL
                  )
                ORDER BY id
                """,
                (
                    participant_id,
                    int(include_archived),
                ),
            ).fetchall()

            estimates = self._observed_estimates(connection, participant_id) if any(
                row["use_auto_estimate"] for row in rows
            ) else {}
            coverage = self._independent_coverage(connection, participant_id)
            results: list[StudyTarget] = []

            for row in rows:
                study_target_id = int(row["id"])

                ranges = self._load_ranges(
                    connection,
                    study_target_id,
                )

                results.append(
                    self._row_to_model(
                        row,
                        ranges,
                        estimates,
                        coverage.get(study_target_id, ()),
                    )
                )

            return results

        finally:
            connection.close()


    def list_active_by_participant(
        self,
        participant_id: str,
    ) -> list[StudyTarget]:
        return self.list_by_participant(
            participant_id,
            include_archived=False,
        )


    @staticmethod
    def _load_ranges(
        connection: sqlite3.Connection,
        study_target_id: int,
    ) -> list[StudyTargetRange]:
        rows = connection.execute(
            """
            SELECT
                sequence_no,
                start_position,
                end_position
            FROM study_target_ranges
            WHERE study_target_id = ?
            ORDER BY sequence_no
            """,
            (study_target_id,),
        ).fetchall()

        return [
            StudyTargetRange(
                sequence_no=int(row["sequence_no"]),
                start_position=int(row["start_position"]),
                end_position=int(row["end_position"]),
            )
            for row in rows
        ]

    @staticmethod
    def _observed_estimates(connection: sqlite3.Connection, participant_id: str) -> dict[int, float]:
        """Use recent recorded minutes for a known range, including partial study."""
        rows = connection.execute(
            """
            SELECT sr.study_target_id, sr.actual_minutes, pi.range_start,
                   COALESCE(sr.actual_end_position, pi.range_end) AS actual_end
            FROM study_results sr
            JOIN plan_items pi ON pi.id = sr.plan_item_id AND pi.study_target_id = sr.study_target_id
            JOIN study_targets st ON st.id = sr.study_target_id AND st.participant_id = sr.participant_id
            WHERE sr.participant_id = ? AND st.use_auto_estimate = 1 AND sr.actual_minutes > 0
              AND pi.range_start IS NOT NULL AND COALESCE(sr.actual_end_position, pi.range_end)
                  BETWEEN pi.range_start AND pi.range_end
              AND (sr.status = 'COMPLETED' OR (sr.status = 'PARTIAL' AND sr.actual_end_position IS NOT NULL))
            ORDER BY sr.id DESC
            """,
            (participant_id,),
        )
        observations: dict[int, list[float]] = {}
        for row in rows:
            samples = observations.setdefault(row["study_target_id"], [])
            if len(samples) < 5:
                samples.append(row["actual_minutes"] / (row["actual_end"] - row["range_start"] + 1))
        return {target_id: median(samples) for target_id, samples in observations.items()}

    @staticmethod
    def _independent_coverage(connection, participant_id, target_id=None):
        rows = connection.execute(
            """SELECT sr.study_target_id, pi.range_start, COALESCE(sr.actual_end_position, pi.range_end)
               FROM independent_material_results ir JOIN study_results sr ON sr.id = ir.study_result_id
               JOIN plan_items pi ON pi.id = sr.plan_item_id
               WHERE sr.participant_id = ? AND (? IS NULL OR sr.study_target_id = ?)
                 AND sr.status IN ('COMPLETED', 'PARTIAL') AND pi.range_start IS NOT NULL
                 AND (sr.status = 'COMPLETED' OR sr.actual_end_position IS NOT NULL)
               ORDER BY sr.study_target_id, pi.range_start""",
            (participant_id, target_id, target_id),
        )
        by_target = {}
        for key, first, last in rows:
            ranges = by_target.setdefault(key, [])
            if ranges and first <= ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], max(ranges[-1][1], last))
            else:
                ranges.append((first, last))
        return {key: tuple(ranges) for key, ranges in by_target.items()}

    @staticmethod
    def _row_to_model(
        row: sqlite3.Row,
        ranges: list[StudyTargetRange],
        estimates: dict[int, float],
        independently_completed: tuple[tuple[int, int], ...] = (),
    ) -> StudyTarget:
        kind = StudyTargetKind(
            row["kind"]
        )

        unit_type = (
            UnitType(row["unit_type"])
            if row["unit_type"] is not None
            else None
        )

        use_auto_estimate = bool(row["use_auto_estimate"])
        stored_estimate = row["estimated_minutes_per_unit"]
        return StudyTarget(
            id=int(row["id"]),
            participant_id=str(row["participant_id"]),
            kind=kind,
            title=str(row["title"]),
            unit_type=unit_type,
            next_position=(
                int(row["next_position"])
                if row["next_position"] is not None
                else None
            ),
            estimated_minutes_per_unit=(
                estimates.get(row["id"], DEFAULT_ESTIMATED_MINUTES_PER_UNIT) if use_auto_estimate
                else float(stored_estimate) if stored_estimate is not None else None
            ),
            use_auto_estimate=use_auto_estimate,
            note=row["note"],
            deadline_date=(
                date.fromisoformat(row["deadline_date"])
                if row["deadline_date"] is not None
                else None
            ),
            ranges=ranges,
            continue_after_time_goal=bool(row["continue_after_time_goal"]),
            cadence=StudyCadence.from_storage(row["study_cadence"]),
            completed_at=from_db_utc(row["completed_at"]) if row["completed_at"] else None,
            independently_completed=independently_completed,
            archived_at=(
                from_db_utc(row["archived_at"])
                if row["archived_at"] is not None
                else None
            ),
        )
