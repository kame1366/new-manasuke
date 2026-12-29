from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from ai.errors import PlanningDataChangedError
from db.connection import transaction
from domain.enums import (
    AttemptStage,
    PlanningTimeMode,
    PlanOperationType,
    StudyTargetKind,
    UnitType,
)
from domain.models import LearningPolicy, StudyTarget, StudyTargetRange
from domain.study_cadence import StudyPattern
from domain.time_rules import JST, to_db_utc
from repositories.availability_repository import (
    AvailabilityRepository,
    DatedAvailabilityRecord,
)
from repositories.goal_repository import GoalRepository
from repositories.learning_policy_repository import LearningPolicyRepository
from repositories.participant_repository import (
    ParticipantRepository,
    TimeSettingsConflictError,
)
from repositories.plan_generation_attempt_repository import (
    PlanGenerationAttemptRepository,
)
from repositories.plan_repository import PlanRepository
from repositories.study_target_repository import StudyTargetRepository
from scripts.migrate import run_migrations
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.planning_time_settings_service import (
    DatedAvailabilityChange,
    PlanningTimeSettingsService,
)
from services.study_target_settings_service import StudyTargetSettingsService
from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID
from ai.chat_advice import ContentChoice, ContentChoices

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=JST)
USER = "learning-flow-user"


@pytest.fixture
def learning_db(tmp_path, monkeypatch):
    db = tmp_path / "learning-flow.db"
    run_migrations(db)
    ParticipantRepository(db).create(USER, NOW)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: NOW)
    monkeypatch.setattr("ui.chat.now_jst", lambda: NOW)
    monkeypatch.setattr("ui.planning_times.now_jst", lambda: NOW)
    return db


def app_at(page):
    app = AppTest.from_file(ROOT / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = USER
    return app.switch_page(page).run()


def insert_plan(db, version):
    with transaction(db) as conn:
        return conn.execute(
            """INSERT INTO plans(participant_id, version_no, created_at, effective_from, horizon_end,
               source_planning_data_version, planning_time_mode, daily_target_minutes, weekend_target_minutes)
               VALUES (?, 1, ?, ?, ?, ?, 'DAILY_TARGET', 60, 120)""",
            (
                USER,
                to_db_utc(NOW),
                to_db_utc(NOW),
                to_db_utc(NOW + timedelta(days=7)),
                version,
            ),
        ).lastrowid


def test_failed_time_save_rolls_back_mode_weekly_times_and_version(learning_db):
    db = learning_db
    participants = ParticipantRepository(db)
    participants.save_time_settings(
        participant_id=USER,
        mode=PlanningTimeMode.DAILY_TARGET,
        daily_target_minutes=60,
        weekend_target_minutes=120,
    )
    service = PlanningTimeSettingsService(db)
    version = participants.get_planning_data_version(USER)
    week = {day: [("18:00", "20:00")] if day < 5 else [] for day in range(7)}
    invalid_event = DatedAvailabilityRecord(0, NOW, NOW - timedelta(hours=1), None)
    with pytest.raises(ValueError, match="終了日時"):
        service.save(
            participant_id=USER,
            expected_version=version,
            mode=PlanningTimeMode.DETAILED,
            weekday_minutes=None,
            weekend_minutes=None,
            weekly_slots=week,
            dated_changes=[DatedAvailabilityChange("busy", invalid_event)],
        )
    assert participants.get_planning_data_version(USER) == version
    assert participants.get_time_settings(USER).mode == PlanningTimeMode.DAILY_TARGET
    assert not AvailabilityRepository(db).list_available_times(USER)

    service.save(
        participant_id=USER,
        expected_version=version,
        mode=PlanningTimeMode.DETAILED,
        weekday_minutes=None,
        weekend_minutes=None,
        weekly_slots=week,
    )
    with pytest.raises(TimeSettingsConflictError):
        service.save(
            participant_id=USER,
            expected_version=version,
            mode=PlanningTimeMode.UNSPECIFIED,
            weekday_minutes=None,
            weekend_minutes=None,
        )
    assert len(AvailabilityRepository(db).list_available_times(USER)) == 5
    assert participants.get_time_settings(USER).weekend_target_minutes == 120


def test_save_and_review_does_not_call_generation_before_confirmation(
    learning_db, monkeypatch
):
    db = learning_db
    participants = ParticipantRepository(db)
    participants.save_time_settings(
        participant_id=USER,
        mode=PlanningTimeMode.DAILY_TARGET,
        daily_target_minutes=60,
        weekend_target_minutes=120,
    )
    StudyTargetRepository(db).create(
        StudyTarget(0, USER, StudyTargetKind.THEME, "英単語")
    )
    plan_id = insert_plan(db, participants.get_planning_data_version(USER))
    generate = Mock(side_effect=RuntimeError("offline provider"))
    monkeypatch.setattr(PlanGenerationApplicationService, "generate", generate)
    app = app_at("pages/02_plan.py")
    key = f"learning-draft:{USER}:time:"
    app.button(key=f"{key}change").click().run()
    app.number_input(key=f"{key}weekday").set_value(90)
    app.button(key=f"{key}save").click().run()
    generate.assert_not_called()
    assert participants.get_time_settings(USER).daily_target_minutes == 90
    assert any(
        "変更内容が計画に反映されていません" in warning.value for warning in app.warning
    )

    app.button(key=f"{key}change").click().run()
    app.number_input(key=f"{key}weekday").set_value(95).run()
    app.button(key=f"{key}review").click().run()
    generate.assert_not_called()
    assert participants.get_time_settings(USER).daily_target_minutes == 95
    next(radio for radio in app.radio if radio.label == "新しい計画をいつから使いますか？").set_value(
        PlanOperationType.REPLAN_TOMORROW
    )
    next(button for button in app.button if button.label == "そのまま計画を作り直す").click().run()
    generate.assert_called_once()
    assert (
        generate.call_args.kwargs["operation_type"] == PlanOperationType.REPLAN_TOMORROW
    )
    assert app.error and not app.exception
    assert [plan.id for plan in PlanRepository(db).list_by_participant(USER)] == [
        plan_id
    ]
    app.run()
    generate.assert_called_once()


def test_content_draft_survives_page_change_and_saved_contents_survive_a_new_session(
    learning_db,
):
    db = learning_db
    app = app_at("pages/01_learning_settings.py")
    prefix = f"learning-draft:{USER}:content:"
    app.button(key="contents-empty-add").click().run()
    app.text_input(key=f"{prefix}title").set_value("英単語").run()
    app.switch_page("app.py").run()
    app.switch_page("pages/01_learning_settings.py").run()
    assert app.text_input(key=f"{prefix}title").value == "英単語"
    app.radio(key=f"{prefix}kind").set_value(StudyTargetKind.THEME).run()
    app.radio(key=f"{prefix}pattern").set_value(StudyPattern.FINISH)
    app.button(key=f"{prefix}save").click().run()
    assert not app.error and not app.exception
    assert len(StudyTargetRepository(db).list_active_by_participant(USER)) == 1
    app = app_at("pages/02_plan.py")
    assert not any(button.key == "plan-setup-targets" for button in app.button)
    assert app.button(key="plan-setup-time")


def test_mana_offers_known_materials_then_saves_selected_drafts(learning_db, monkeypatch):
    from ui import chat

    advice = Mock(return_value=ContentChoices(choices=[
        ContentChoice(material=0, action="practice"), ContentChoice(material=1, action="review"),
    ]))
    monkeypatch.setattr(chat, "request_advice", advice)
    app = app_at("pages/01_learning_settings.py")
    app.button(key="contents-consult").click().run()
    app.sidebar.chat_input[0].set_value("2027-01-15の数学の小テストに備えたい").run()
    app.sidebar.chat_input[0].set_value("学校の問題集と授業プリントがある").run()
    assert advice.call_args.kwargs["materials"] == ("学校の問題集", "授業プリント")
    assert not StudyTargetRepository(learning_db).list_by_participant(USER)
    picker = next(widget for widget in app.sidebar.multiselect if widget.label == "追加したい候補")
    picker.set_value(list(app.session_state[f"manasuke_chat_{USER}_suggested_contents"])).run()
    next(button for button in app.sidebar.button if button.label == "選んだ候補を確認").click().run()
    assert not app.error and not app.exception

    prefix = f"learning-draft:{USER}:content:"
    assert app.text_input(key=f"{prefix}batch-0-title").value == "学校の問題集を解く"
    assert app.text_input(key=f"{prefix}batch-1-title").value == "授業プリントを復習する"
    for index in range(2):
        draft = f"{prefix}batch-{index}-"
        assert app.date_input(key=f"{draft}deadline").value.isoformat() == "2027-01-15"
        app.radio(key=f"{draft}kind").set_value(StudyTargetKind.THEME).run()
        app.radio(key=f"{draft}pattern").set_value(StudyPattern.FINISH).run()
    app.button(key=f"{prefix}batch-save").click().run()
    assert not app.error and not app.exception
    assert [target.title for target in StudyTargetRepository(learning_db).list_by_participant(USER)] == [
        "学校の問題集を解く", "授業プリントを復習する",
    ]


def test_concurrent_generation_cannot_use_a_replaced_plan_confirmation(learning_db):
    db = learning_db
    version = ParticipantRepository(db).get_planning_data_version(USER)
    plan_id = insert_plan(db, version)
    attempts = PlanGenerationAttemptRepository(db)
    with pytest.raises(PlanningDataChangedError):
        attempts.start(
            participant_id=USER,
            operation_type=PlanOperationType.INITIAL,
            now=NOW,
            stale_after=timedelta(minutes=30),
            expected_state=(version, 0),
        )
    assert attempts.get_current_in_progress(USER) is None
    assert [plan.id for plan in PlanRepository(db).list_by_participant(USER)] == [
        plan_id
    ]


def test_changed_inputs_close_only_the_outdated_deadline_confirmation(learning_db):
    db = learning_db
    attempts = PlanGenerationAttemptRepository(db)
    attempt = attempts.start(
        participant_id=USER,
        operation_type=PlanOperationType.INITIAL,
        now=NOW,
        stale_after=timedelta(minutes=30),
    )
    with transaction(db) as conn:
        attempts.advance_stage_in_transaction(
            conn,
            participant_id=USER,
            attempt_id=attempt.id,
            next_stage=AttemptStage.AWAITING_GOAL_DECISION,
            now=NOW,
        )
    assert not attempts.discard_outdated_decision(participant_id=USER, now=NOW)
    StudyTargetRepository(db).create(
        StudyTarget(0, USER, StudyTargetKind.THEME, "英作文")
    )
    assert attempts.discard_outdated_decision(participant_id=USER, now=NOW)
    assert attempts.get_by_id(USER, attempt.id).error_type == "PLANNING_DATA_CHANGED"
    assert not attempts.discard_outdated_decision(participant_id=USER, now=NOW)


def test_observed_estimate_uses_actual_range_and_manual_value_wins(learning_db):
    db = learning_db
    repo = StudyTargetRepository(db)
    target_id = repo.create(
        StudyTarget(
            0,
            USER,
            StudyTargetKind.MATERIAL,
            "数学",
            unit_type=UnitType.PAGE,
            next_position=1,
            estimated_minutes_per_unit=3.0,
            use_auto_estimate=True,
            ranges=[StudyTargetRange(0, 1, 10)],
        )
    )
    assert repo.get_by_id(USER, target_id).estimated_minutes_per_unit == 3
    participants = ParticipantRepository(db)
    plan_id = insert_plan(db, participants.get_planning_data_version(USER))
    stamp = to_db_utc(NOW)
    with transaction(db) as conn:
        item_id = conn.execute(
            """INSERT INTO plan_items(plan_id, study_target_id, study_date, sequence_in_day, origin,
               planned_minutes, range_start, range_end, created_at) VALUES (?, ?, ?, 0, 'SYSTEM_GENERATED', 60, 1, 10, ?)""",
            (plan_id, target_id, NOW.date().isoformat(), stamp),
        ).lastrowid
        conn.execute(
            """INSERT INTO study_results(participant_id, plan_item_id, study_target_id, status,
               actual_end_position, actual_minutes, created_at, updated_at) VALUES (?, ?, ?, 'PARTIAL', 4, 20, ?, ?)""",
            (USER, item_id, target_id, stamp, stamp),
        )
    (target,) = repo.list_active_by_participant(USER)
    assert target.estimated_minutes_per_unit == 5
    assert not StudyTargetSettingsService(db).can_edit_ranges(USER, target.id)
    StudyTargetSettingsService(db).update_settings(
        participant_id=USER,
        study_target_id=target.id,
        title=target.title,
        note=None,
        deadline_date=None,
        estimated_minutes_per_unit=7,
        policy=LearningPolicy.default_for_target(target),
        expected_version=participants.get_planning_data_version(USER),
        use_auto_estimate=False,
    )
    saved = repo.get_by_id(USER, target.id)
    assert not saved.use_auto_estimate and saved.estimated_minutes_per_unit == 7
    assert saved.ranges == target.ranges
    assert (
        LearningPolicyRepository(db).get_by_study_target(USER, target.id).purpose == ""
    )
    assert not GoalRepository(db).list_active_by_participant(USER)
