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
        *,
        login_session: tuple[str, datetime] | None = None,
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
            if login_session is not None:
                token_hash, expires_at = login_session
                self._insert_session(connection, login_id, token_hash, expires_at, created_at)

    @staticmethod
    def _insert_session(
        connection: sqlite3.Connection,
        login_id: str,
        token_hash: str,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        connection.execute(
            "DELETE FROM account_sessions WHERE expires_at <= ?",
            (to_db_utc(now),),
        )
        connection.execute(
            """
            INSERT INTO account_sessions (token_hash, participant_id, expires_at)
            VALUES (?, ?, ?)
            """,
            (token_hash, login_id, to_db_utc(expires_at)),
        )

    def create_session(
        self,
        login_id: str,
        token_hash: str,
        expires_at: datetime,
        now: datetime,
        *,
        verified_password_hash: str,
    ) -> bool:
        with transaction(self._db_path, immediate=True) as connection:
            # The credentials may have been changed since password verification.
            if connection.execute(
                """
                SELECT 1 FROM participant_credentials
                WHERE participant_id = ? AND password_hash = ?
                """,
                (login_id, verified_password_hash),
            ).fetchone() is None:
                return False
            self._insert_session(connection, login_id, token_hash, expires_at, now)
        return True

    def get_session_participant(self, token_hash: str, now: datetime) -> str | None:
        connection = connect(self._db_path)
        try:
            row = connection.execute(
                """
                SELECT participant_id FROM account_sessions
                WHERE token_hash = ? AND expires_at > ?
                """,
                (token_hash, to_db_utc(now)),
            ).fetchone()
            return None if row is None else str(row["participant_id"])
        finally:
            connection.close()

    def revoke_session(self, token_hash: str) -> None:
        with transaction(self._db_path) as connection:
            connection.execute(
                "DELETE FROM account_sessions WHERE token_hash = ?",
                (token_hash,),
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
