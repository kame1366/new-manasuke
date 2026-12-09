import shutil
import sqlite3

import pytest

from db.connection import connect
from scripts.migrate import DEFAULT_MIGRATIONS_DIR, run_migrations


EXPECTED_TABLES = {
    "schema_migrations",
    "participants",
    "study_targets",
    "study_target_ranges",
    "goals",
    "goal_ranges",
    "learning_policies",
    "available_times",
    "busy_events",
    "extra_available_times",
    "plans",
    "plan_items",
    "plan_item_adjustments",
    "study_results",
    "study_result_revisions",
    "plan_generation_attempts",
    "plan_goal_decisions",
    "plan_feasibility_snapshots",
    "plan_feasibility_deadline_snapshots",
    "ai_interactions",
}


def test_initial_migration_creates_all_tables(
    tmp_path,
):
    db_path = tmp_path / "test.db"

    applied = run_migrations(
        db_path
    )

    assert applied == [1, 2, 3, 4, 5]

    connection = connect(
        db_path
    )

    try:
        rows = connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            """
        ).fetchall()

        actual_tables = {
            row["name"]
            for row in rows
        }

        assert EXPECTED_TABLES <= actual_tables
        assert not {
            "museum_credits",
            "museum_exhibits",
        } & actual_tables

        museum_index = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'index'
              AND name = 'idx_museum_single_running_ai'
            """
        ).fetchone()
        assert museum_index is None

    finally:
        connection.close()


def test_migrations_are_idempotent(
    tmp_path,
):
    db_path = tmp_path / "test.db"

    first = run_migrations(
        db_path
    )

    second = run_migrations(
        db_path
    )

    assert first == [1, 2, 3, 4, 5]
    assert second == []

    connection = connect(
        db_path
    )

    try:
        count = connection.execute(
            """
            SELECT COUNT(*)
            FROM schema_migrations
            """
        ).fetchone()[0]

        assert count == 5

    finally:
        connection.close()


def test_museum_removal_migration_cleans_only_museum_ai_interactions(
    tmp_path,
):
    db_path = tmp_path / "test.db"
    previous_migrations_dir = tmp_path / "previous_migrations"
    previous_migrations_dir.mkdir()

    for version in range(1, 5):
        migration = next(
            DEFAULT_MIGRATIONS_DIR.glob(f"{version:03d}_*.sql")
        )
        shutil.copyfile(
            migration,
            previous_migrations_dir / migration.name,
        )

    assert run_migrations(
        db_path,
        previous_migrations_dir,
    ) == [1, 2, 3, 4]

    connection = connect(db_path)

    try:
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
                "participant-001",
                "2026-10-03T00:00:00Z",
            ),
        )
        connection.executemany(
            """
            INSERT INTO ai_interactions (
                participant_id,
                operation_type,
                created_at,
                prompt_version,
                model_name,
                status
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                (
                    "participant-001",
                    "MUSEUM_STORY_GENERATION",
                    "2026-10-03T00:00:00Z",
                    "museum-story-v1",
                    "test-model",
                    "SUCCEEDED",
                ),
                (
                    "participant-001",
                    "PLAN_GENERATION",
                    "2026-10-03T00:00:00Z",
                    "plan-v1",
                    "test-model",
                    "SUCCEEDED",
                ),
            ),
        )
        museum_interaction_id = connection.execute(
            """
            SELECT id
            FROM ai_interactions
            WHERE operation_type = 'MUSEUM_STORY_GENERATION'
            """
        ).fetchone()["id"]
        connection.execute(
            """
            INSERT INTO museum_credits (
                participant_id,
                study_result_id,
                source_plan_item_id,
                source_created_at,
                credited_units,
                last_seen_status,
                first_credited_at,
                last_seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "participant-001",
                1,
                1,
                "2026-10-03T00:00:00Z",
                2,
                "COMPLETED",
                "2026-10-03T00:00:00Z",
                "2026-10-03T00:00:00Z",
            ),
        )
        connection.execute(
            """
            INSERT INTO museum_exhibits (
                participant_id,
                exhibit_key,
                unlocked_at,
                story_status,
                story_text,
                ai_interaction_id
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "participant-001",
                "first",
                "2026-10-03T00:00:00Z",
                "READY",
                "A completed story.",
                museum_interaction_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO museum_exhibits (
                participant_id,
                exhibit_key,
                unlocked_at,
                related_exhibit_key
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                "participant-001",
                "second",
                "2026-10-03T00:00:00Z",
                "first",
            ),
        )
        connection.commit()

    finally:
        connection.close()

    assert run_migrations(db_path) == [5]

    connection = connect(db_path)

    try:
        museum_interactions = connection.execute(
            """
            SELECT COUNT(*)
            FROM ai_interactions
            WHERE operation_type = 'MUSEUM_STORY_GENERATION'
            """
        ).fetchone()[0]
        other_interactions = connection.execute(
            """
            SELECT COUNT(*)
            FROM ai_interactions
            WHERE operation_type = 'PLAN_GENERATION'
            """
        ).fetchone()[0]

        assert museum_interactions == 0
        assert other_interactions == 1

        museum_objects = connection.execute(
            """
            SELECT COUNT(*)
            FROM sqlite_master
            WHERE name IN (
                'museum_credits',
                'museum_exhibits',
                'idx_museum_single_running_ai'
            )
            """
        ).fetchone()[0]
        assert museum_objects == 0

    finally:
        connection.close()


def test_foreign_key_rejects_unknown_participant(
    tmp_path,
):
    db_path = tmp_path / "test.db"

    run_migrations(
        db_path
    )

    connection = connect(
        db_path
    )

    try:
        with pytest.raises(
            sqlite3.IntegrityError
        ):
            connection.execute(
                """
                INSERT INTO study_targets (
                    participant_id,
                    kind,
                    title,
                    unit_type,
                    next_position,
                    estimated_minutes_per_unit,
                    created_at,
                    updated_at
                )
                VALUES (
                    ?,
                    ?,
                    ?,
                    ?,
                    ?,
                    ?,
                    ?,
                    ?
                )
                """,
                (
                    "does-not-exist",
                    "MATERIAL",
                    "数学",
                    "PAGE",
                    1,
                    5.0,
                    "2026-10-03T00:00:00Z",
                    "2026-10-03T00:00:00Z",
                ),
            )

    finally:
        connection.close()


def test_only_one_in_progress_attempt_per_participant(
    tmp_path,
):
    db_path = tmp_path / "test.db"

    run_migrations(
        db_path
    )

    connection = connect(
        db_path
    )

    try:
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
                "participant-001",
                "2026-10-03T00:00:00Z",
            ),
        )

        connection.execute(
            """
            INSERT INTO plan_generation_attempts (
                participant_id,
                operation_type,
                source_planning_data_version,
                status,
                stage,
                started_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "participant-001",
                "INITIAL",
                0,
                "IN_PROGRESS",
                "FEASIBILITY",
                "2026-10-03T00:00:00Z",
                "2026-10-03T00:00:00Z",
            ),
        )

        with pytest.raises(
            sqlite3.IntegrityError
        ):
            connection.execute(
                """
                INSERT INTO plan_generation_attempts (
                    participant_id,
                    operation_type,
                    source_planning_data_version,
                    status,
                    stage,
                    started_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "participant-001",
                    "REPLAN_NOW",
                    0,
                    "IN_PROGRESS",
                    "FEASIBILITY",
                    "2026-10-03T01:00:00Z",
                    "2026-10-03T01:00:00Z",
                ),
            )

    finally:
        connection.close()
