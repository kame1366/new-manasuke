from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

from db.connection import connect, transaction
from domain.enums import StudyResultStatus
from domain.mana_motivation import (
    REACTIONS,
    Reaction,
    StudySummary,
    StudyWeek,
    WeeklyReport,
    has_study,
    last_finished_week,
)
from domain.time_rules import JST, from_db_utc, to_db_utc, to_jst

logger = logging.getLogger(__name__)


def _study_summary(
    connection: sqlite3.Connection, participant_id: str, end: date, *, start: date | None = None,
) -> StudySummary:
    rows = connection.execute(
        """
        SELECT pi.study_date, pi.start_at, sr.status, sr.actual_minutes,
               st.kind = 'MATERIAL' AND sr.status = 'COMPLETED' AND
               COALESCE(sr.actual_end_position, pi.range_end) = (
                   SELECT end_position FROM study_target_ranges
                   WHERE study_target_id = st.id ORDER BY sequence_no DESC LIMIT 1
               ) AS material_finished
        FROM study_results sr
        JOIN plan_items pi ON pi.id = sr.plan_item_id AND pi.study_target_id = sr.study_target_id
        JOIN plans p ON p.id = pi.plan_id AND p.participant_id = sr.participant_id
        JOIN study_targets st ON st.id = sr.study_target_id AND st.participant_id = sr.participant_id
        WHERE sr.participant_id = :participant AND sr.status IN ('COMPLETED', 'PARTIAL')
          AND (pi.study_date < :end AND (:start IS NULL OR pi.study_date >= :start)
               OR pi.study_date IS NULL AND pi.start_at < :end_utc
               AND (:start_utc IS NULL OR pi.start_at >= :start_utc))
        """,
        {
            "participant": participant_id,
            "start": start.isoformat() if start else None,
            "end": end.isoformat(),
            "start_utc": to_db_utc(datetime.combine(start, time.min, JST)) if start else None,
            "end_utc": to_db_utc(datetime.combine(end, time.min, JST)),
        },
    )
    days: set[date] = set()
    completions: Counter[date] = Counter()
    first_material_completion = None
    for row in rows:
        status = StudyResultStatus(row["status"])
        if not has_study(status, row["actual_minutes"]):
            continue
        day = (date.fromisoformat(row["study_date"]) if row["study_date"]
               else to_jst(from_db_utc(row["start_at"])).date())
        days.add(day)
        if status == StudyResultStatus.COMPLETED:
            completions[day] += 1
        if row["material_finished"] and (first_material_completion is None or day < first_material_completion):
            first_material_completion = day
    return StudySummary(tuple(sorted(days)), completions, first_material_completion)


def _unlocked(connection: sqlite3.Connection, participant_id: str) -> tuple[Reaction, ...]:
    ids = {row["reaction_id"] for row in connection.execute(
        "SELECT reaction_id FROM mana_reactions WHERE participant_id = ?", (participant_id,)
    )}
    return tuple(reaction for reaction in REACTIONS if reaction.id in ids)


def _missing_reactions(
    connection: sqlite3.Connection, participant_id: str, today: date, unlocked: tuple[Reaction, ...],
) -> list[tuple[Reaction, date]]:
    if len(unlocked) == len(REACTIONS):
        return []
    summary = _study_summary(connection, participant_id, today + timedelta(days=1))
    return [
        (reaction, day)
        for reaction in REACTIONS
        if reaction not in unlocked and (day := reaction.earned_on(summary)) is not None
    ]


def _save_reactions(
    connection: sqlite3.Connection, participant_id: str, reactions: list[tuple[Reaction, date]],
    celebrate_on: date | None,
) -> None:
    connection.executemany(
        """
        INSERT INTO mana_reactions (participant_id, reaction_id, celebrate_on)
        VALUES (?, ?, ?) ON CONFLICT (participant_id, reaction_id) DO NOTHING
        """,
        [(participant_id, reaction.id, day.isoformat() if day == celebrate_on else None)
         for reaction, day in reactions],
    )


def _sync_safely(
    connection: sqlite3.Connection, participant_id: str, today: date, *, celebrate: bool,
) -> bool:
    # A failure in the optional growth state must leave the result transaction usable.
    connection.execute("SAVEPOINT mana_growth")
    try:
        missing = _missing_reactions(connection, participant_id, today, _unlocked(connection, participant_id))
        _save_reactions(connection, participant_id, missing, today if celebrate else None)
    except Exception:
        logger.exception("Could not reconcile Mana reactions")
        connection.execute("ROLLBACK TO mana_growth")
        return False
    finally:
        connection.execute("RELEASE mana_growth")
    return True


@contextmanager
def study_result_transaction(
    db_path: Path, participant_id: str, now: datetime, *, record_day: date | None = None,
) -> Iterator[sqlite3.Connection]:
    """Reconcile within the result's write lock so another tab cannot take a new unlock as history."""
    today = to_jst(now).date()
    with transaction(db_path, immediate=True) as connection:
        before_synced = _sync_safely(connection, participant_id, today, celebrate=False)
        yield connection
        _sync_safely(connection, participant_id, today, celebrate=before_synced and record_day == today)


class ManaMotivationRepository:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)

    def study_days(self, participant_id: str, today: date) -> int:
        with closing(connect(self._db_path)) as connection:
            return len(_study_summary(connection, participant_id, today + timedelta(days=1)).days)

    def reactions(self, participant_id: str, today: date) -> tuple[Reaction, ...]:
        with closing(connect(self._db_path)) as connection:
            unlocked = _unlocked(connection, participant_id)
            if not _missing_reactions(connection, participant_id, today, unlocked):
                return unlocked
        with transaction(self._db_path, immediate=True) as connection:
            missing = _missing_reactions(connection, participant_id, today, _unlocked(connection, participant_id))
            _save_reactions(connection, participant_id, missing, celebrate_on=None)
            return _unlocked(connection, participant_id)

    def claim_reactions(self, participant_id: str, today: date) -> tuple[Reaction, ...]:
        with transaction(self._db_path, immediate=True) as connection:
            ids = {row["reaction_id"] for row in connection.execute(
                """UPDATE mana_reactions SET celebrate_on = NULL
                   WHERE participant_id = ? AND celebrate_on = ?
                   RETURNING reaction_id""",
                (participant_id, today.isoformat()),
            )}
        return tuple(reaction for reaction in REACTIONS if reaction.id in ids)

    def report(self, participant_id: str, week: date) -> WeeklyReport:
        previous = week - timedelta(days=7)
        with closing(connect(self._db_path)) as connection:
            summary = _study_summary(connection, participant_id, week + timedelta(days=7), start=previous)
        return WeeklyReport(StudyWeek.from_summary(week, summary), StudyWeek.from_summary(previous, summary))

    def offered_week(self, participant_id: str, today: date) -> date | None:
        week = last_finished_week(today)
        with closing(connect(self._db_path)) as connection:
            participant = connection.execute(
                "SELECT last_mana_report_week FROM participants WHERE id = ?", (participant_id,)
            ).fetchone()
            if participant is None or (participant[0] is not None and participant[0] >= week.isoformat()):
                return None
            summary = _study_summary(connection, participant_id, week + timedelta(days=7), start=week)
            return week if summary.days else None

    def acknowledge_week(self, participant_id: str, week: date) -> bool:
        week_text = week.isoformat()
        with transaction(self._db_path, immediate=True) as connection:
            cursor = connection.execute(
                """UPDATE participants SET last_mana_report_week = ?
                   WHERE id = ? AND (last_mana_report_week IS NULL OR last_mana_report_week < ?)""",
                (week_text, participant_id, week_text),
            )
            return cursor.rowcount == 1
