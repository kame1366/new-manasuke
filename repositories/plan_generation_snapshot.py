"""Optimistic conflict check for plan/result changes without a data-version bump."""

import hashlib
import json

from ai.errors import PlanningDataChangedError


def plan_snapshot(connection, participant_id: str) -> str:
    digest = hashlib.sha256()
    for query in (
        "SELECT * FROM plans WHERE participant_id = ? ORDER BY id",
        "SELECT pi.* FROM plan_items pi JOIN plans p ON p.id = pi.plan_id WHERE p.participant_id = ? ORDER BY pi.id",
        "SELECT * FROM study_results WHERE participant_id = ? ORDER BY id",
    ):
        for row in connection.execute(query, (participant_id,)):
            digest.update(json.dumps(list(row), ensure_ascii=False).encode())
    return digest.hexdigest()


def assert_plan_snapshot(connection, participant_id: str, expected: str | None):
    if expected is not None and plan_snapshot(connection, participant_id) != expected:
        raise PlanningDataChangedError(
            "Plan or study results changed during generation"
        )


def item_signature(row) -> str:
    fields = (
        "study_target_id",
        "start_at",
        "end_at",
        "study_date",
        "sequence_in_day",
        "origin",
        "is_cancelled",
        "planned_minutes",
        "range_start",
        "range_end",
        "work_description",
        "review_minutes",
    )
    return hashlib.sha256(
        json.dumps([row[field] for field in fields], ensure_ascii=False).encode()
    ).hexdigest()


def save_item_reason(connection, item_id, reason):
    if reason:
        row = connection.execute(
            "SELECT * FROM plan_items WHERE id = ?", (item_id,)
        ).fetchone()
        connection.execute(
            "INSERT INTO plan_item_reasons VALUES (?, ?, ?)",
            (item_id, reason, item_signature(row)),
        )
