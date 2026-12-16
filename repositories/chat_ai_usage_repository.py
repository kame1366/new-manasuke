from __future__ import annotations

from datetime import datetime, time, timedelta
from enum import StrEnum
from pathlib import Path

from db.connection import transaction
from domain.time_rules import JST, now_jst, to_db_utc, to_jst


class ReservationDenied(StrEnum):
    DAILY = "daily"
    PER_MINUTE = "per_minute"
    DUPLICATE = "duplicate"


class ChatAIUsageRepository:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    def reserve(
        self, *, participant_id: str, submission_id: str, daily: int, per_minute: int
    ) -> int | ReservationDenied:
        with transaction(self._db_path, immediate=True) as conn:
            # Read the clock after acquiring the write lock. Keep the established
            # UTC text format and store the subsecond component separately.
            now = to_jst(now_jst())
            window_start = now - timedelta(seconds=60)
            day_start = datetime.combine(now.date(), time.min, JST)
            next_day = day_start + timedelta(days=1)
            if conn.execute(
                "SELECT 1 FROM chat_ai_usage WHERE participant_id = ? AND submission_id = ?",
                (participant_id, submission_id),
            ).fetchone():
                return ReservationDenied.DUPLICATE
            daily_count = conn.execute(
                """
                SELECT COUNT(*) FROM chat_ai_usage
                WHERE participant_id = ? AND reserved_at >= ? AND reserved_at < ?
                """,
                (participant_id, to_db_utc(day_start), to_db_utc(next_day)),
            ).fetchone()[0]
            if daily_count >= daily:
                return ReservationDenied.DAILY
            recent_count = conn.execute(
                """
                SELECT COUNT(*) FROM chat_ai_usage
                WHERE participant_id = ?
                  AND (reserved_at, reserved_microsecond) > (?, ?)
                  AND (reserved_at, reserved_microsecond) <= (?, ?)
                """,
                (
                    participant_id,
                    to_db_utc(window_start),
                    window_start.microsecond,
                    to_db_utc(now),
                    now.microsecond,
                ),
            ).fetchone()[0]
            if recent_count >= per_minute:
                return ReservationDenied.PER_MINUTE
            reservation = conn.execute(
                """
                INSERT INTO chat_ai_usage
                    (participant_id, submission_id, reserved_at, reserved_microsecond, status)
                VALUES (?, ?, ?, ?, 'reserved')
                """,
                (participant_id, submission_id, to_db_utc(now), now.microsecond),
            ).lastrowid
            assert reservation is not None
            return reservation

    def finish(
        self,
        reservation: int,
        *,
        status: str,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        with transaction(self._db_path) as conn:
            conn.execute(
                """
                UPDATE chat_ai_usage SET status = ?, input_tokens = ?, output_tokens = ?
                WHERE id = ? AND status = 'reserved'
                """,
                (status, input_tokens, output_tokens, reservation),
            )
