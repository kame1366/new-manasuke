from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from db.connection import connect, transaction
from domain.time_rules import to_db_utc
from repositories.participant_repository import ParticipantRepository


class AccountRepository:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._db_path = Path(db_path)

    def create(
        self,
        login_id: str,
        password_hash: str,
        created_at: datetime,
    ) -> None:
        with transaction(self._db_path) as connection:
            ParticipantRepository(self._db_path).insert(
                connection,
                login_id,
                created_at,
            )
            self.insert_credentials(
                connection,
                login_id,
                password_hash,
                created_at,
            )

    @staticmethod
    def insert_credentials(
        connection: sqlite3.Connection,
        login_id: str,
        password_hash: str,
        created_at: datetime,
    ) -> None:
        connection.execute(
            """
            INSERT INTO participant_credentials (
                participant_id,
                password_hash,
                created_at
            )
            VALUES (?, ?, ?)
            """,
            (
                login_id,
                password_hash,
                to_db_utc(created_at),
            ),
        )

    def get_password_hash(
        self,
        login_id: str,
    ) -> str | None:
        connection = connect(self._db_path)

        try:
            row = connection.execute(
                """
                SELECT password_hash
                FROM participant_credentials
                WHERE participant_id = ?
                """,
                (login_id,),
            ).fetchone()
            return None if row is None else str(row["password_hash"])
        finally:
            connection.close()

    def has_account(
        self,
        login_id: str,
    ) -> bool:
        return self.get_password_hash(login_id) is not None

    def count_accounts(self) -> int:
        connection = connect(self._db_path)

        try:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM participant_credentials"
            ).fetchone()
            return int(row["count"])
        finally:
            connection.close()
