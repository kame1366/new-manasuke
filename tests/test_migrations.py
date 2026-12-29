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
    "plan_item_reasons",
    "participant_credentials",
    "account_sessions",
    "chat_ai_usage",
    "mana_reactions",
    "withdrawn_study_results",
    "independent_material_results",
}


def test_study_cadence_migration_flags_only_ambiguous_themes(tmp_path):
    from domain.study_cadence import StudyCadence, StudyFrequency, StudyPattern
    from repositories.study_target_repository import StudyTargetRepository
    from services.study_target_settings_service import StudyTargetSettingsService

    db = tmp_path / "before-cadence.db"
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if not migration.name.startswith(("019_", "020_")):
            shutil.copyfile(migration, previous / migration.name)
    run_migrations(db, previous)
    stamp = "2026-12-27T10:00:00Z"
    with connect(db) as conn:
        conn.execute("INSERT INTO participants(id,created_at) VALUES('learner',?)", (stamp,))
        for title, explicit, archived in [("テスト直し", 0, None), ("予習", 1, None), ("休止中の復習", 0, stamp)]:
            conn.execute(
                """INSERT INTO study_targets(participant_id,kind,title,continue_after_time_goal,archived_at,
                   created_at,updated_at) VALUES ('learner','THEME',?,?,?,?,?)""", (title, explicit, archived, stamp, stamp),
            )
    assert run_migrations(db) == [19, 20]
    targets = StudyTargetRepository(db)
    ambiguous, continuing, paused = targets.list_by_participant("learner")
    assert ambiguous.cadence.pattern == paused.cadence.pattern == StudyPattern.UNCONFIRMED
    assert continuing.cadence is None and continuing.continue_after_time_goal
    confirmed = StudyCadence(StudyPattern.REPEAT, StudyFrequency.WEEKLY, 2)
    StudyTargetSettingsService(db).confirm_cadences("learner", {ambiguous.id: confirmed}, expected_version=0)
    assert run_migrations(db) == []
    assert targets.get_by_id("learner", ambiguous.id).cadence == confirmed
    assert targets.get_by_id("learner", paused.id).archived_at == paused.archived_at
    with connect(db) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_initial_migration_creates_all_tables(
    tmp_path,
):
    db_path = tmp_path / "test.db"

    applied = run_migrations(
        db_path
    )

    assert applied == [1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]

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

    assert first == [1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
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

        assert count == len(first)

    finally:
        connection.close()


def test_chat_usage_migration_preserves_a_version_11_database(tmp_path):
    db_path = tmp_path / "before-chat-usage.db"
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if int(migration.name.split("_", 1)[0]) <= 11:
            shutil.copyfile(migration, previous / migration.name)
    assert run_migrations(db_path, previous)[-1] == 11
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO participants (id, created_at, last_chat_reflection_offer_date)
            VALUES ('existing', '2026-10-03T00:00:00Z', '2026-12-15')
            """
        )

    assert run_migrations(db_path) == [12, 13, 14, 15, 16, 17, 18, 19, 20]
    assert run_migrations(db_path) == []
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_ai_usage").fetchone()[0] == 0
        assert conn.execute(
            "SELECT last_chat_reflection_offer_date FROM participants WHERE id = 'existing'"
        ).fetchone()[0] == "2026-12-15"


def test_account_migration_preserves_existing_participant_data(
    tmp_path,
):
    db_path = tmp_path / "test.db"
    previous_migrations_dir = tmp_path / "previous_migrations"
    previous_migrations_dir.mkdir()

    for version in range(1, 4):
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
    ) == [1, 2, 3]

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
        connection.commit()

    finally:
        connection.close()

    assert run_migrations(db_path) == [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]

    connection = connect(db_path)

    try:
        participant = connection.execute(
            """
            SELECT id, planning_data_version
            FROM participants
            WHERE id = ?
            """,
            ("participant-001",),
        ).fetchone()
        credential_count = connection.execute(
            "SELECT COUNT(*) FROM participant_credentials"
        ).fetchone()[0]

        assert tuple(participant) == ("participant-001", 0)
        assert credential_count == 0

    finally:
        connection.close()


def test_daily_item_migration_preserves_plan_items_and_result_history(
    tmp_path,
):
    db_path = tmp_path / "legacy-plan.db"
    legacy_migrations_dir = tmp_path / "legacy_migrations"
    legacy_migrations_dir.mkdir()
    for version in (1, 2, 3, 6, 7, 8):
        migration = next(
            DEFAULT_MIGRATIONS_DIR.glob(f"{version:03d}_*.sql")
        )
        shutil.copyfile(migration, legacy_migrations_dir / migration.name)
    run_migrations(db_path, legacy_migrations_dir)

    connection = connect(db_path)
    try:
        connection.execute(
            "INSERT INTO participants (id, planning_data_version, created_at) VALUES (?, 0, ?)",
            ("participant-legacy", "2026-12-01T00:00:00Z"),
        )
        connection.execute(
            """
            INSERT INTO study_targets (
                id, participant_id, kind, title, created_at, updated_at
            ) VALUES (17, 'participant-legacy', 'THEME', '既存テーマ', ?, ?)
            """,
            ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        )
        connection.execute(
            """
            INSERT INTO plans (
                id, participant_id, version_no, created_at, effective_from,
                horizon_end, source_planning_data_version
            ) VALUES (23, 'participant-legacy', 1, ?, ?, ?, 0)
            """,
            (
                "2026-12-01T00:00:00Z",
                "2026-12-01T00:00:00Z",
                "2026-12-08T00:00:00Z",
            ),
        )
        connection.execute(
            """
            INSERT INTO plan_items (
                id, plan_id, study_target_id, start_at, end_at, origin,
                planned_minutes, created_at
            ) VALUES (41, 23, 17, ?, ?, 'USER_MODIFIED', 30, ?)
            """,
            (
                "2026-12-02T09:00:00Z",
                "2026-12-02T09:30:00Z",
                "2026-12-01T00:00:00Z",
            ),
        )
        connection.execute(
            """
            INSERT INTO plan_item_adjustments (
                id, plan_item_id, adjustment_type, created_at,
                old_snapshot_json, new_snapshot_json
            ) VALUES (51, 41, 'MOVE', ?, '{}', '{}')
            """,
            ("2026-12-01T01:00:00Z",),
        )
        connection.execute(
            """
            INSERT INTO study_results (
                id, participant_id, plan_item_id, study_target_id, status,
                actual_minutes, created_at, updated_at
            ) VALUES (61, 'participant-legacy', 41, 17, 'COMPLETED', 25, ?, ?)
            """,
            ("2026-12-02T10:00:00Z", "2026-12-02T10:00:00Z"),
        )
        connection.execute(
            """
            INSERT INTO study_result_revisions (
                id, study_result_id, revised_at, old_snapshot_json, new_snapshot_json
            ) VALUES (71, 61, ?, '{}', '{}')
            """,
            ("2026-12-03T00:00:00Z",),
        )
        connection.commit()
    finally:
        connection.close()

    assert run_migrations(db_path) == [9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
    connection = connect(db_path)
    try:
        item = connection.execute(
            "SELECT id, start_at, end_at, study_date FROM plan_items WHERE id = 41"
        ).fetchone()
        result = connection.execute(
            "SELECT id, plan_item_id, actual_minutes FROM study_results WHERE id = 61"
        ).fetchone()
        adjustment = connection.execute(
            "SELECT id, plan_item_id FROM plan_item_adjustments WHERE id = 51"
        ).fetchone()
        revision = connection.execute(
            "SELECT id, study_result_id FROM study_result_revisions WHERE id = 71"
        ).fetchone()
        foreign_key_issues = connection.execute("PRAGMA foreign_key_check").fetchall()

        assert tuple(item) == (
            41,
            "2026-12-02T09:00:00Z",
            "2026-12-02T09:30:00Z",
            None,
        )
        assert tuple(result) == (61, 41, 25)
        assert tuple(adjustment) == (51, 41)
        assert tuple(revision) == (71, 61)
        assert foreign_key_issues == []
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


def test_theme_continuation_migration_preserves_existing_targets_goals_and_results(tmp_path):
    db = tmp_path / "legacy-theme.db"
    previous = tmp_path / "previous-theme"
    previous.mkdir()
    for migration in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if int(migration.name.split("_", 1)[0]) <= 14:
            shutil.copyfile(migration, previous / migration.name)
    assert run_migrations(db, previous)[-1] == 14
    with connect(db) as conn:
        stamp = '2026-12-15T00:00:00Z'
        conn.execute("INSERT INTO participants(id, created_at) VALUES ('p', ?)", (stamp,))
        target_id = conn.execute("INSERT INTO study_targets(participant_id, kind, title, created_at, updated_at) VALUES ('p','THEME','英語予習',?,?)", (stamp, stamp)).lastrowid
        conn.execute("INSERT INTO goals(participant_id, study_target_id, goal_type, title, deadline_at, importance, target_minutes, created_at, updated_at) VALUES ('p',?,'TEST','目標','2026-12-20T00:00:00Z','MEDIUM',30,?,?)", (target_id, stamp, stamp))
        plan_id = conn.execute("INSERT INTO plans(participant_id, version_no, created_at, effective_from, horizon_end, source_planning_data_version) VALUES ('p',1,?,?, '2026-12-22T00:00:00Z',0)", (stamp, stamp)).lastrowid
        item = conn.execute("INSERT INTO plan_items(plan_id, study_target_id, start_at, end_at, origin, planned_minutes, created_at) VALUES (?,?,'2026-12-15T01:00:00Z','2026-12-15T01:30:00Z','SYSTEM_GENERATED',30,?)", (plan_id, target_id, stamp)).lastrowid
        conn.execute("INSERT INTO study_results(participant_id, plan_item_id, study_target_id, status, actual_minutes, created_at, updated_at) VALUES ('p',?,?,'COMPLETED',30,?,?)", (item, target_id, stamp, stamp))
        before = {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in ('participants','study_targets','goals','plans','plan_items','study_results','study_result_revisions')}
    assert run_migrations(db) == [15, 16, 17, 18, 19, 20]
    assert run_migrations(db) == []
    with connect(db) as conn:
        for table, rows in before.items():
            actual = [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            if table == 'study_targets':
                assert actual == [(*r, 0, 0, None, None, None) for r in rows]
            elif table == 'participants':
                assert actual == [(*r, None, None) for r in rows]
            elif table == 'plans':
                assert actual == [(*r, None) for r in rows]
            elif table == 'plan_items':
                assert actual == [(*r, None, None) for r in rows]
            else:
                assert actual == rows


def test_weekend_target_migration_preserves_existing_daily_targets(tmp_path):
    db = tmp_path / "daily-target.db"
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if int(migration.name.split("_", 1)[0]) <= 15:
            shutil.copyfile(migration, previous / migration.name)
    assert run_migrations(db, previous)[-1] == 15
    with connect(db) as conn:
        stamp = "2026-12-15T00:00:00Z"
        conn.execute(
            "INSERT INTO participants(id, created_at, planning_time_mode, daily_target_minutes) VALUES ('p', ?, 'DAILY_TARGET', 75)",
            (stamp,),
        )
        conn.execute(
            """INSERT INTO plans(participant_id, version_no, created_at, effective_from,
                horizon_end, source_planning_data_version, planning_time_mode, daily_target_minutes)
                VALUES ('p', 1, ?, ?, '2026-12-22T00:00:00Z', 0, 'DAILY_TARGET', 60)""",
            (stamp, stamp),
        )
    assert run_migrations(db) == [16, 17, 18, 19, 20]
    assert run_migrations(db) == []
    with connect(db) as conn:
        assert tuple(conn.execute("SELECT daily_target_minutes, weekend_target_minutes FROM participants").fetchone()) == (75, 75)
        assert tuple(conn.execute("SELECT daily_target_minutes, weekend_target_minutes FROM plans").fetchone()) == (60, 60)


def test_optional_learning_inputs_preserve_saved_estimate_and_purpose(tmp_path):
    from domain.enums import Importance, StudyTargetKind, UnitType
    from domain.models import LearningPolicy, StudyTarget, StudyTargetRange
    from domain.time_rules import now_jst
    from repositories.learning_policy_repository import LearningPolicyRepository
    from repositories.participant_repository import ParticipantRepository
    from repositories.study_target_repository import StudyTargetRepository

    db = tmp_path / "pre-learning-inputs.db"
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for path in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name.split("_", 1)[0]) < 18:
            (migrations / path.name).write_bytes(path.read_bytes())
    run_migrations(db, migrations_dir=migrations)
    ParticipantRepository(db).create("learner", now_jst())
    stamp = "2026-12-27T00:00:00Z"
    with connect(db) as conn:
        target_id = conn.execute(
            """INSERT INTO study_targets(participant_id, kind, title, unit_type, next_position,
               estimated_minutes_per_unit, created_at, updated_at) VALUES ('learner', 'MATERIAL', '数学', 'PAGE', 20, 6.5, ?, ?)""",
            (stamp, stamp),
        ).lastrowid
        conn.execute("INSERT INTO study_target_ranges(study_target_id, sequence_no, start_position, end_position) VALUES (?,?,?,?)", (target_id, 0, 20, 50))
        conn.execute(
            """INSERT INTO learning_policies(participant_id, study_target_id, purpose, policy_priority,
               normal_sessions_per_week, normal_minutes, minimum_sessions_per_week, minimum_minutes, created_at, updated_at)
               VALUES ('learner', ?, '定期テストの見直し', 'HIGH', 2, 20, 1, 10, ?, ?)""",
            (target_id, stamp, stamp),
        )
    assert run_migrations(db) == [18, 19, 20]
    target = StudyTargetRepository(db).get_by_id("learner", target_id)
    assert target == StudyTarget(target_id, "learner", StudyTargetKind.MATERIAL, "数学", unit_type=UnitType.PAGE,
                                 next_position=20, estimated_minutes_per_unit=6.5, ranges=[StudyTargetRange(0, 20, 50)])
    assert LearningPolicyRepository(db).get_by_study_target("learner", target_id) == LearningPolicy(
        target_id, "定期テストの見直し", Importance.HIGH, 2, 20, 1, 10,
    )
    with connect(db) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
