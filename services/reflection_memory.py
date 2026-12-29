from __future__ import annotations

import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ai.reflection_models import MemoryProposal, safe_memory
from db.connection import transaction
from domain.models import ReflectionSession
from domain.time_rules import to_db_utc
from services.reflection_facts import Fact


@dataclass(frozen=True)
class SavedReflection:
    key: str | int
    content: str
    version: int
    target_id: int | None
    study_day: str
    title: str | None


@dataclass(frozen=True)
class MemoryContext:
    revision: int
    enabled: bool
    summaries: tuple[SavedReflection, ...] = ()
    insights: tuple[SavedReflection, ...] = ()

    def payload(self) -> dict:
        return {"enabled": self.enabled,
                "recent": [{"day": item.study_day, "text": item.content} for item in self.summaries],
                "insights": [{"id": item.key, "target": item.target_id, "text": item.content}
                             for item in self.insights]}


@dataclass(frozen=True)
class PendingMemory:
    session_id: str
    study_day: date
    turn: int
    revision: int
    target_id: int
    text: str
    replacement: SavedReflection | None


def minimized_answer(text: str) -> str:
    # Consult only the current turn. Remove common direct identifiers before API submission.
    return re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:\+?81[- ]?)?0\d{1,4}[- ()]?\d{1,4}[- ]?\d{3,4}|"
                  r"https?://\S+|(?:パスワード|暗証番号|APIキー|住所|学校名|本名)\s*[=:：は]\s*[^\s。、]+",
                  "［省略］", text, flags=re.IGNORECASE)[:1000]


def _preference(db, owner: str) -> tuple[bool, int]:
    row = db.execute("SELECT enabled, revision FROM reflection_preferences WHERE participant_id = ?", (owner,)).fetchone()
    return (bool(row["enabled"]), row["revision"]) if row else (False, 0)


class ReflectionMemory:
    def __init__(self, path: str | Path, owner: str) -> None:
        self.path = path
        self.owner = owner

    def preference(self) -> tuple[bool, int]:
        with transaction(self.path) as db:
            return _preference(db, self.owner)

    def set_preference(self, enabled: bool, *, expected: int) -> bool:
        with transaction(self.path, immediate=True) as db:
            if _preference(db, self.owner)[1] != expected:
                return False
            db.execute("""
                INSERT INTO reflection_preferences(participant_id, enabled) VALUES (?, ?)
                ON CONFLICT(participant_id) DO UPDATE SET enabled = excluded.enabled,
                    revision = revision + 1
            """, (self.owner, int(enabled)))
            return True

    def list_saved(self, *, offset: int = 0) -> tuple[tuple[SavedReflection, ...], tuple[SavedReflection, ...]]:
        with transaction(self.path) as db:
            return (_summaries(db, self.owner, limit=20, offset=offset),
                    _insights(db, self.owner, limit=20, offset=offset))

    def counts(self) -> tuple[int, int]:
        with transaction(self.path) as db:
            return _counts(db, self.owner)

    def export(self) -> dict:
        with transaction(self.path) as db:
            enabled, _ = _preference(db, self.owner)
            summaries = _summaries(db, self.owner, limit=-1)
            insights = _insights(db, self.owner, limit=-1)
        return {"enabled": enabled, "summaries": [asdict(item) for item in summaries],
                "insights": [asdict(item) for item in insights]}

    def related(self, day: date, target_ids: set[int], *, before_today: bool = False) -> MemoryContext:
        with transaction(self.path) as db:
            enabled, revision = _preference(db, self.owner)
            if not enabled or not target_ids:
                return MemoryContext(revision, enabled)
            end = day - timedelta(days=int(before_today))
            return MemoryContext(revision, enabled, _summaries(db, self.owner, limit=3, targets=target_ids,
                                                              start=end - timedelta(days=6), end=end),
                                 _insights(db, self.owner, limit=5, targets=target_ids, end=end,
                                           recent=(day - timedelta(days=180)).isoformat()))

    def edit(self, item: SavedReflection, text: str, now: datetime) -> bool:
        text = text.strip()
        if not safe_memory(text):
            return False
        summary = isinstance(item.key, str)
        table, field = ("reflection_summaries", "session_id") if summary else ("reflection_insights", "id")
        try:
            with transaction(self.path, immediate=True) as db:
                cursor = db.execute(f"""
                    UPDATE {table} SET content = ?, version = version + 1, updated_at = ?
                    WHERE participant_id = ? AND {field} = ? AND version = ?
                """, (text, to_db_utc(now), self.owner, item.key, item.version))
                if cursor.rowcount != 1:
                    return False
                if isinstance(item.key, str):
                    _protect_source(db, self.owner, item.key)
                else:
                    db.execute("""
                        UPDATE reflection_summaries SET content = ?, version = version + 1, updated_at = ?
                        WHERE participant_id = ? AND session_id = (
                            SELECT session_id FROM reflection_insights WHERE participant_id = ? AND id = ?)
                          AND content = ?
                    """, (text, to_db_utc(now), self.owner, self.owner, item.key, item.content))
                self._advance(db)
                return True
        except sqlite3.IntegrityError:
            return False

    def delete(self, item: SavedReflection) -> bool:
        with transaction(self.path, immediate=True) as db:
            if isinstance(item.key, str):
                cursor = db.execute("""
                    DELETE FROM reflection_summaries WHERE participant_id = ? AND session_id = ? AND version = ?
                    RETURNING session_id
                """, (self.owner, item.key, item.version))
            else:
                cursor = db.execute("""
                    DELETE FROM reflection_insights WHERE participant_id = ? AND id = ? AND version = ?
                    RETURNING session_id
                """, (self.owner, item.key, item.version))
            row = cursor.fetchone()
            cursor.close()
            if not row:
                return False
            source = row["session_id"]
            if isinstance(item.key, int):
                _refresh_source(db, self.owner, source)
            _protect_source(db, self.owner, source)
            self._advance(db)
            return True

    def delete_all(self, expected: int, counts: tuple[int, int]) -> bool:
        with transaction(self.path, immediate=True) as db:
            if _preference(db, self.owner)[1] != expected or _counts(db, self.owner) != counts:
                return False
            db.execute("""INSERT OR IGNORE INTO reflection_forgotten_sessions
                          SELECT participant_id, session_id FROM reflection_summaries WHERE participant_id = ?""",
                       (self.owner,))
            db.execute("DELETE FROM reflection_summaries WHERE participant_id = ?", (self.owner,))
            self._advance(db)
            return True

    def _advance(self, db) -> None:
        db.execute("UPDATE reflection_preferences SET revision = revision + 1 WHERE participant_id = ?", (self.owner,))


def _counts(db: sqlite3.Connection, owner: str) -> tuple[int, int]:
    row = db.execute("""
        SELECT (SELECT COUNT(*) FROM reflection_summaries WHERE participant_id = ?),
               (SELECT COUNT(*) FROM reflection_insights WHERE participant_id = ?)
    """, (owner, owner)).fetchone()
    return row[0], row[1]


def _protect_source(db: sqlite3.Connection, owner: str, source: str) -> None:
    db.execute("INSERT OR IGNORE INTO reflection_forgotten_sessions VALUES (?, ?)", (owner, source))


def _refresh_source(db: sqlite3.Connection, owner: str, source: str) -> None:
    # After removing an insight, the old summary may still repeat it.
    survivor = db.execute("""SELECT content FROM reflection_insights WHERE participant_id = ? AND session_id = ?
                             ORDER BY id DESC LIMIT 1""", (owner, source)).fetchone()
    if survivor:
        db.execute("""UPDATE reflection_summaries SET content = ?, version = version + 1
                      WHERE participant_id = ? AND session_id = ?""", (survivor["content"], owner, source))
    else:
        db.execute("DELETE FROM reflection_summaries WHERE participant_id = ? AND session_id = ?", (owner, source))


def _summaries(db, owner, *, limit, offset=0, targets=(), start=None, end=None):
    conditions, args = _context_filter(targets, start, end)
    return tuple(SavedReflection(row["session_id"], row["content"], row["version"],
                                 row["target_id"], row["study_day"], row["title"])
                 for row in db.execute(f"""
        SELECT s.*, t.title FROM reflection_summaries s
        LEFT JOIN study_targets t ON t.id = s.target_id AND t.participant_id = s.participant_id
        WHERE s.participant_id = ? {conditions}
        ORDER BY s.study_day DESC, s.updated_at DESC, s.session_id LIMIT ? OFFSET ?
    """, (owner, *args, limit, offset)))


def _insights(db, owner, *, limit, offset=0, targets=(), recent=None, end=None):
    conditions, args = _context_filter(targets, None, end)
    return tuple(SavedReflection(row["id"], row["content"], row["version"],
                                 row["target_id"], row["study_day"], row["title"])
                 for row in db.execute(f"""
        SELECT i.*, s.study_day, t.title FROM reflection_insights i
        JOIN reflection_summaries s ON s.participant_id = i.participant_id AND s.session_id = i.session_id
        JOIN study_targets t ON t.id = i.target_id AND t.participant_id = i.participant_id
        WHERE i.participant_id = ? {conditions} AND (? IS NULL OR i.updated_at >= ?)
        ORDER BY i.updated_at DESC, i.id DESC LIMIT ? OFFSET ?
    """, (owner, *args, recent, recent, limit, offset)))


def _context_filter(targets, start, end):
    conditions, args = [], []
    if targets:
        conditions.append(f"t.id IN ({','.join('?' for _ in targets)}) AND t.archived_at IS NULL")
        args.extend(targets)
    if start:
        conditions.append("s.study_day >= ?")
        args.append(start.isoformat())
    if end:
        conditions.append("s.study_day <= ?")
        args.append(end.isoformat())
    return "".join(f" AND {condition}" for condition in conditions), args


def reflection_memory_context(path: Path, owner: str, day: date, targets: set[int]) -> MemoryContext:
    try:
        return ReflectionMemory(path, owner).related(day, targets)
    except sqlite3.Error:
        return MemoryContext(0, False)


def save_proposal(path, state: ReflectionSession, context: MemoryContext, proposal: MemoryProposal,
                  facts: tuple[Fact, ...], answer: str, now: datetime) -> tuple[bool, PendingMemory | None]:
    if not context.enabled or proposal.quote not in answer or not safe_memory(proposal.quote):
        return False, None
    if re.search(r"(?:覚え|保存|記憶)(?:なくて|ないで|しない|しなくて)|保存せず|忘れて", answer):
        return False, None
    target = next((fact.target_id for fact in facts if fact.fact_id == proposal.fact_id), None)
    related = next((item for item in context.insights if item.key == proposal.related_id and item.target_id == target), None)
    if proposal.related_id is not None and related is None:
        return False, None
    if proposal.action == "duplicate" or (related is not None and related.content == proposal.quote):
        return False, None
    # Automatic verbatim excerpts have direct evidence. A paraphrase or replacement needs confirmation.
    if target is not None and (proposal.action == "confirm" or (proposal.action == "add" and
             (proposal.summary not in proposal.quote or related is not None))):
        return False, PendingMemory(state.id, state.day, state.version, context.revision, target,
                                    proposal.summary, related if proposal.action == "confirm" else None)
    insight = proposal.quote if target is not None and proposal.action == "add" else None
    return _save(path, state.owner, state.id, state.day, state.version, context.revision,
                 target, proposal.quote, insight, now), None


def confirm_proposal(path: Path, owner: str, pending: PendingMemory, now: datetime) -> bool:
    return _save(path, owner, pending.session_id, pending.study_day, pending.turn, pending.revision,
                 pending.target_id, pending.text, pending.text, now, related=pending.replacement)


def _save(path, owner, session_id, day, version, revision, target, summary, insight, now, *, related=None):
    if not safe_memory(summary) or (insight and (target is None or not safe_memory(insight))):
        return False
    try:
        with transaction(path, immediate=True) as db:
            if _preference(db, owner) != (True, revision) or db.execute("""
                SELECT 1 FROM reflection_forgotten_sessions WHERE participant_id = ? AND session_id = ?
            """, (owner, session_id)).fetchone():
                return False
            if target is not None and not db.execute("""SELECT 1 FROM study_targets WHERE id = ?
                                                        AND participant_id = ? AND archived_at IS NULL""",
                                                     (target, owner)).fetchone():
                return False
            if insight and related is None and db.execute("""
                SELECT 1 FROM reflection_insights WHERE participant_id = ? AND target_id = ? AND content = ?
            """, (owner, target, insight)).fetchone():
                return False
            if db.execute("""
                SELECT 1 FROM reflection_summaries WHERE participant_id = ? AND study_day = ?
                  AND target_id IS ? AND content = ? AND session_id <> ?
            """, (owner, day.isoformat(), target, summary, session_id)).fetchone():
                return False
            updated_at = to_db_utc(now)
            updated = db.execute("""
                INSERT INTO reflection_summaries VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(participant_id, session_id) DO UPDATE SET
                    content = excluded.content, target_id = excluded.target_id,
                    version = excluded.version, updated_at = excluded.updated_at
                WHERE reflection_summaries.version < excluded.version
            """, (owner, session_id, day.isoformat(), summary, target, version, updated_at)).rowcount
            if not updated:
                return False
            if insight and related:
                previous = db.execute("""SELECT session_id FROM reflection_insights
                    WHERE id = ? AND participant_id = ? AND target_id = ? AND version = ?""",
                    (related.key, owner, target, related.version)).fetchone()
                if previous is None:
                    raise sqlite3.IntegrityError("Reflection was edited")
                changed = db.execute("""UPDATE reflection_insights SET content = ?, version = version + 1,
                    session_id = ?, updated_at = ? WHERE id = ? AND participant_id = ? AND target_id = ? AND version = ?""",
                    (insight, session_id, updated_at, related.key, owner, target, related.version)).rowcount
                if not changed:
                    raise sqlite3.IntegrityError("Reflection was edited")
                if previous["session_id"] != session_id:
                    _refresh_source(db, owner, previous["session_id"])
                    _protect_source(db, owner, previous["session_id"])
                db.execute("UPDATE reflection_preferences SET revision = revision + 1 WHERE participant_id = ?", (owner,))
            elif insight:
                db.execute("""INSERT INTO reflection_insights(participant_id, session_id, target_id, content, updated_at)
                              VALUES (?, ?, ?, ?, ?) ON CONFLICT(participant_id, target_id, content) DO NOTHING""",
                           (owner, session_id, target, insight, updated_at))
            return True
    except sqlite3.Error:
        return False
