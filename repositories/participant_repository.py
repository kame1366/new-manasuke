from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from db.connection import (
    connect,
    transaction,
)
from domain.enums import PlanningTimeMode
from domain.errors import (
    DomainValidationError,
)
from domain.models import ParticipantTimeSettings
from domain.time_rules import (
    to_db_utc,
)


class TimeSettingsConflictError(RuntimeError):
    pass


class ParticipantRepository:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(
            db_path
        )

    def get_time_settings(
        self,
        participant_id: str,
    ) -> ParticipantTimeSettings | None:
        connection = connect(self._db_path)
        try:
            row = connection.execute(
                """
                SELECT planning_time_mode, daily_target_minutes, weekend_target_minutes
                FROM participants
                WHERE id = ?
                """,
                (participant_id,),
            ).fetchone()
            if row is None:
                return None
            mode = row["planning_time_mode"]
            return ParticipantTimeSettings(
                mode=(PlanningTimeMode(mode) if mode is not None else None),
                daily_target_minutes=(
                    int(row["daily_target_minutes"])
                    if row["daily_target_minutes"] is not None
                    else None
                ),
                weekend_target_minutes=row["weekend_target_minutes"],
            )
        finally:
            connection.close()

    def save_time_settings(
        self,
        *,
        participant_id: str,
        mode: PlanningTimeMode,
        daily_target_minutes: int | None,
        weekend_target_minutes: int | None = None,
        expected_version: int | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        if not isinstance(mode, PlanningTimeMode):
            raise DomainValidationError("invalid planning time mode")
        if daily_target_minutes is not None and (
            daily_target_minutes <= 0 or daily_target_minutes % 5 != 0
        ):
            raise DomainValidationError(
                "daily_target_minutes must be a positive multiple of 5"
            )
        if mode == PlanningTimeMode.DAILY_TARGET and daily_target_minutes is None:
            raise DomainValidationError(
                "daily target mode requires daily_target_minutes"
            )
        if weekend_target_minutes is not None and (
            weekend_target_minutes <= 0 or weekend_target_minutes % 5 != 0
        ):
            raise DomainValidationError(
                "weekend_target_minutes must be a positive multiple of 5"
            )
        if weekend_target_minutes is None:
            weekend_target_minutes = daily_target_minutes

        with (transaction(self._db_path) if connection is None else nullcontext(connection)) as conn:
            cursor = conn.execute(
                """
                UPDATE participants
                SET planning_time_mode = ?,
                    daily_target_minutes = COALESCE(?, daily_target_minutes),
                    weekend_target_minutes = COALESCE(?, weekend_target_minutes),
                    planning_data_version = planning_data_version + 1
                WHERE id = ? AND (? IS NULL OR planning_data_version = ?)
                """,
                (mode.value, daily_target_minutes, weekend_target_minutes,
                 participant_id, expected_version, expected_version),
            )
            if cursor.rowcount != 1:
                if expected_version is not None:
                    raise TimeSettingsConflictError("他の操作で変更されました。最新の時間設定を開き直してください。")
                raise DomainValidationError(f"participant not found: {participant_id}")

    def create(
        self,
        participant_id: str,
        created_at: datetime,
    ) -> None:
        with transaction(
            self._db_path
        ) as connection:
            self.insert(
                connection,
                participant_id,
                created_at,
            )

    def insert(
        self,
        connection: sqlite3.Connection,
        participant_id: str,
        created_at: datetime,
    ) -> None:
        normalized_id = (
            participant_id.strip()
        )

        if not normalized_id:
            raise DomainValidationError(
                "participant_id must not be empty"
            )

        connection.execute(
            """
            INSERT INTO participants (
                id,
                planning_data_version,
                created_at
            )
            VALUES (?, 0, ?)
            """,
            (
                normalized_id,
                to_db_utc(
                    created_at
                ),
            ),
        )

    def exists(
        self,
        participant_id: str,
    ) -> bool:
        connection = connect(
            self._db_path
        )

        try:
            row = connection.execute(
                """
                SELECT 1
                FROM participants
                WHERE id = ?
                """,
                (
                    participant_id,
                ),
            ).fetchone()

            return row is not None

        finally:
            connection.close()

    def get_planning_data_version(
        self,
        participant_id: str,
    ) -> int | None:
        connection = connect(
            self._db_path
        )

        try:
            return (
                self
                .get_planning_data_version_in_transaction(
                    connection,
                    participant_id,
                )
            )

        finally:
            connection.close()

    @staticmethod
    def get_planning_data_version_in_transaction(
        connection: sqlite3.Connection,
        participant_id: str,
    ) -> int | None:
        row = connection.execute(
            """
            SELECT planning_data_version
            FROM participants
            WHERE id = ?
            """,
            (
                participant_id,
            ),
        ).fetchone()

        if row is None:
            return None

        return int(
            row[
                "planning_data_version"
            ]
        )

    @staticmethod
    def increment_planning_data_version(
        connection: sqlite3.Connection,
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
                "participant not found: "
                f"{participant_id}"
            )
