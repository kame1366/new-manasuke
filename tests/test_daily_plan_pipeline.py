from datetime import datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

pytestmark = pytest.mark.usefixtures("mock_day_planning")

from db.connection import connect, transaction
from domain.enums import (
    AttemptStatus,
    GoalMode,
    GoalType,
    Importance,
    PlanItemOrigin,
    PlanningTimeMode,
    PlanOperationType,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.models import AvailableTime, Goal, GoalRange, StudyTarget, StudyTargetRange
from domain.time_rules import JST
from planning.replan_rules import UserModifiedConflictError
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_generation_attempt_repository import (
    PlanGenerationAttemptRepository,
)
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from scripts.migrate import run_migrations
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from services.study_result_service import StudyResultService
from services.study_target_archive_service import StudyTargetArchiveService
from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID


def _database(tmp_path, mode, daily_target_minutes=None):
    db_path = tmp_path / "daily-plan.db"
    run_migrations(db_path)
    participants = ParticipantRepository(db_path)
    participants.create(
        "participant-daily",
        datetime(2026, 12, 15, 9, 0, tzinfo=JST),
    )
    participants.save_time_settings(
        participant_id="participant-daily",
        mode=mode,
        daily_target_minutes=daily_target_minutes,
    )
    StudyTargetRepository(db_path).create(
        StudyTarget(
            id=0,
            participant_id="participant-daily",
            kind=StudyTargetKind.MATERIAL,
            title="数学ワーク",
            unit_type=UnitType.PAGE,
            next_position=1,
            estimated_minutes_per_unit=3,
            ranges=[StudyTargetRange(0, 1, 30)],
        )
    )
    return db_path


def _generate(db_path):
    return PlanGenerationApplicationService(db_path=db_path).generate(
        participant_id="participant-daily",
        operation_type=PlanOperationType.INITIAL,
        now=datetime(2026, 12, 15, 10, 0, tzinfo=JST),
    )


def test_daily_target_generation_saves_clockless_plan_without_availability(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)

    result = _generate(db_path)

    assert result.succeeded
    assert result.plan.time_mode is PlanningTimeMode.DAILY_TARGET
    assert result.plan.daily_target_minutes == 60
    items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=result.plan.id,
    )
    assert items
    assert all(item.start_at is None and item.end_at is None for item in items)
    assert all(item.study_date is not None for item in items)
    assert sum(item.planned_minutes for item in items) == 90
    assert sorted(item.range_start for item in items) == [1, 21]

    connection = connect(db_path)
    try:
        row = connection.execute(
            "SELECT start_at, end_at, study_date FROM plan_items WHERE plan_id = ?",
            (result.plan.id,),
        ).fetchone()
        assert row["start_at"] is None
        assert row["end_at"] is None
        assert row["study_date"] is not None
    finally:
        connection.close()


def test_unspecified_generation_ignores_saved_daily_target_and_availability(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.UNSPECIFIED, 60)

    result = _generate(db_path)

    assert result.succeeded
    assert result.plan.time_mode is PlanningTimeMode.UNSPECIFIED
    assert result.plan.daily_target_minutes is None
    items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=result.plan.id,
    )
    assert items
    assert all(item.start_at is None and item.end_at is None for item in items)
    assert sum(item.planned_minutes for item in items) == 90


@pytest.mark.parametrize("mode", [PlanningTimeMode.UNSPECIFIED, PlanningTimeMode.DAILY_TARGET])
def test_daily_plan_displays_registered_theme_names_for_new_and_existing_plans(tmp_path, monkeypatch, mode):
    db_path = _database(tmp_path, mode, 60 if mode == PlanningTimeMode.DAILY_TARGET else None)
    participant_id = "participant-daily"
    titles = ("英作文の練習", "日本史の復習")
    targets = StudyTargetRepository(db_path)
    theme_ids = [
        targets.create(StudyTarget(id=0, participant_id=participant_id, kind=StudyTargetKind.THEME, title=title))
        for title in titles
    ]
    now = datetime(2026, 12, 15, 10, 0, tzinfo=JST)
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    next(button for button in app.button if button.label == "計画を作成する").click().run()

    assert not app.exception
    assert not app.error
    assert [message.value for message in app.toast] == ["新しい学習計画を作成しました"]
    assert app.toast[0].icon == ":material/check_circle:"
    assert app.toast[0].proto.duration == 4
    legacy_description = "目的に沿った演習に取り組み、要点を3つ記録する"
    labels = [message.value for message in app.markdown]
    assert all(title in labels for title in titles)
    assert any("数学ワーク ページ" in label for label in labels)
    assert all(legacy_description not in label for label in labels)

    plans = PlanRepository(db_path)
    (plan,) = plans.list_by_participant(participant_id)
    items = plans.list_items(participant_id=participant_id, plan_id=plan.id)
    theme_items = [item for item in items if item.study_target_id in theme_ids]
    assert {item.study_target_id for item in theme_items} == set(theme_ids)
    assert all(item.work_description is None for item in theme_items)
    assert all(item.range_start is None and item.range_end is None for item in theme_items)

    # Simulate a plan saved by the previous version without regenerating it.
    with transaction(db_path) as connection:
        connection.executemany(
            "UPDATE plan_items SET work_description = ? WHERE id = ?",
            [(legacy_description, item.id) for item in theme_items],
        )
    app.run()
    assert not app.exception
    assert not app.toast
    labels = [message.value for message in app.markdown]
    assert all(title in labels for title in titles)
    assert all(legacy_description not in label for label in labels)
    assert len(plans.list_by_participant(participant_id)) == 1

    if mode == PlanningTimeMode.UNSPECIFIED:
        # The record selector also needs to distinguish the two themes.
        app.sidebar.chat_input[0].set_value("/完了").run()
        assert not app.exception
        selector = next(field for field in app.sidebar.selectbox if "記録する学習予定" in field.label)
        assert all(any(title in label for label in selector.options) for title in titles)
        assert all(legacy_description not in label for label in selector.options)


def test_daily_task_can_be_recorded_today_and_replanned_without_duplicate_range(
    tmp_path,
):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    initial = _generate(db_path)
    initial_items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=initial.plan.id,
    )
    today_item = min(initial_items, key=lambda item: item.sequence_in_day or 0)
    assert today_item.study_date.isoformat() == "2026-12-15"

    StudyResultService(db_path=db_path).record(
        participant_id="participant-daily",
        plan_item_id=today_item.id,
        status=StudyResultStatus.COMPLETED,
        actual_end_position=today_item.range_end,
        now=datetime(2026, 12, 15, 10, 5, tzinfo=JST),
    )

    updated = PlanGenerationApplicationService(db_path=db_path).generate(
        participant_id="participant-daily",
        operation_type=PlanOperationType.REPLAN_TOMORROW,
        now=datetime(2026, 12, 15, 10, 10, tzinfo=JST),
    )

    assert updated.succeeded
    updated_items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=updated.plan.id,
    )
    assert updated_items
    assert min(item.range_start for item in updated_items) == 21
    assert all(item.range_start >= 21 for item in updated_items)


def test_archived_task_is_excluded_from_explicit_replan_and_keeps_history(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    targets = StudyTargetRepository(db_path)
    participants = ParticipantRepository(db_path)
    (original,) = targets.list_active_by_participant(participant_id)
    initial = _generate(db_path)
    plans = PlanRepository(db_path)
    initial_items = plans.list_items(participant_id=participant_id, plan_id=initial.plan.id)
    today_item = min(initial_items, key=lambda item: item.study_date)
    StudyResultService(db_path=db_path).record(
        participant_id=participant_id,
        plan_item_id=today_item.id,
        status=StudyResultStatus.PARTIAL,
        actual_end_position=today_item.range_start + 9,
        now=datetime(2026, 12, 15, 10, 5, tzinfo=JST),
    )
    results = StudyResultRepository(db_path)
    recorded = results.get_by_plan_item(participant_id=participant_id, plan_item_id=today_item.id)
    progress = targets.get_by_id(participant_id, original.id)
    assert recorded is not None
    assert progress is not None and progress.next_position == 11
    other_id = targets.create(StudyTarget(
        id=0, participant_id=participant_id, kind=StudyTargetKind.MATERIAL,
        title="英語ワーク", unit_type=UnitType.PAGE, next_position=1,
        estimated_minutes_per_unit=3, ranges=[StudyTargetRange(0, 1, 30)],
    ))
    archive = StudyTargetArchiveService(db_path)
    archive.archive_study_target(
        participant_id=participant_id, study_target_id=original.id,
        expected_version=participants.get_planning_data_version(participant_id),
    )
    assert len(plans.list_by_participant(participant_id)) == 1
    assert plans.list_items(participant_id=participant_id, plan_id=initial.plan.id) == initial_items

    updated = PlanGenerationApplicationService(db_path=db_path).generate(
        participant_id=participant_id,
        operation_type=PlanOperationType.REPLAN_TOMORROW,
        now=datetime(2026, 12, 15, 10, 10, tzinfo=JST),
    )
    assert updated.succeeded
    updated_items = plans.list_items(participant_id=participant_id, plan_id=updated.plan.id)
    assert {item.study_target_id for item in updated_items} == {other_id}
    archive.restore_study_target(
        participant_id=participant_id, study_target_id=original.id,
        expected_version=participants.get_planning_data_version(participant_id),
    )
    assert targets.get_by_id(participant_id, original.id) == progress
    assert results.get_by_plan_item(participant_id=participant_id, plan_item_id=today_item.id) == recorded


def test_daily_today_task_can_remain_unrecorded_during_replan(tmp_path):
    db = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    initial = _generate(db).plan
    service = PlanGenerationApplicationService(db_path=db)
    participant = "participant-daily"
    now = datetime(2026, 12, 15, 10, 5, tzinfo=JST)
    preview = service.preview(participant_id=participant, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now)
    assert not preview.blocked and len(preview.unrecorded_material) == 1
    updated = service.generate(participant_id=participant, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now)
    assert updated.succeeded and updated.plan.id != initial.id
    assert not StudyResultRepository(db).list_plan_results(participant_id=participant, plan_id=initial.id)


@pytest.mark.parametrize("operation", [PlanOperationType.REPLAN_NOW, PlanOperationType.REPLAN_TOMORROW])
def test_replan_page_records_missed_material_and_reuses_remaining_range(tmp_path, monkeypatch, operation):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    original = _generate(db_path).plan
    plans = PlanRepository(db_path)
    first, second = plans.list_items(participant_id=participant_id, plan_id=original.id)
    now = datetime(2026, 12, 16, 10, 5, tzinfo=JST)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    app.button(key="review-plan").click().run()
    next(radio for radio in app.main.radio if radio.label == "新しい計画をいつから使いますか？").set_value(operation).run()

    assert not next(button for button in app.main.button if button.label == "そのまま計画を作り直す").disabled
    selection = next(widget for widget in app.main.multiselect if widget.label == "記録し忘れた勉強はありますか？")
    assert len(selection.options) == 2
    selection.set_value([first.id]).run()
    next(button for button in app.main.button if button.label == "完了を記録して計画を作り直す").click().run()
    assert not app.error and not app.exception
    results = StudyResultRepository(db_path).list_plan_results(participant_id=participant_id, plan_id=original.id)
    assert set(results) == {first.id}
    assert results[first.id].status == StudyResultStatus.COMPLETED
    original_after, updated = plans.list_by_participant(participant_id)
    assert original_after.id == original.id
    updated_items = plans.list_items(participant_id=participant_id, plan_id=updated.id)
    assert min(item.range_start for item in updated_items) == second.range_start


def test_daily_manual_future_item_blocks_replan_without_losing_old_plan(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    initial = _generate(db_path)
    items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=initial.plan.id,
    )
    today_item = min(items, key=lambda item: item.study_date)
    StudyResultService(db_path=db_path).record(
        participant_id="participant-daily",
        plan_item_id=today_item.id,
        status=StudyResultStatus.COMPLETED,
        actual_end_position=today_item.range_end,
        now=datetime(2026, 12, 15, 10, 5, tzinfo=JST),
    )
    future_item = next(
        item for item in items if item.study_date > today_item.study_date
    )
    with transaction(db_path) as connection:
        connection.execute(
            "UPDATE plan_items SET origin = ? WHERE id = ?",
            (PlanItemOrigin.USER_MODIFIED.value, future_item.id),
        )

    with pytest.raises(UserModifiedConflictError, match="計画を作り直してください"):
        PlanGenerationApplicationService(db_path=db_path).generate(
            participant_id="participant-daily",
            operation_type=PlanOperationType.REPLAN_NOW,
            now=datetime(2026, 12, 15, 10, 10, tzinfo=JST),
        )

    assert [
        plan.id
        for plan in PlanRepository(db_path).list_by_participant("participant-daily")
    ] == [initial.plan.id]


def test_daily_partial_result_replans_only_remaining_material_range(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    initial = _generate(db_path)
    items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=initial.plan.id,
    )
    today_item = min(items, key=lambda item: item.study_date)

    StudyResultService(db_path=db_path).record(
        participant_id="participant-daily",
        plan_item_id=today_item.id,
        status=StudyResultStatus.PARTIAL,
        actual_end_position=today_item.range_start + 9,
        now=datetime(2026, 12, 15, 10, 5, tzinfo=JST),
    )
    updated = PlanGenerationApplicationService(db_path=db_path).generate(
        participant_id="participant-daily",
        operation_type=PlanOperationType.REPLAN_TOMORROW,
        now=datetime(2026, 12, 15, 10, 10, tzinfo=JST),
    )

    assert updated.succeeded
    updated_items = PlanRepository(db_path).list_items(
        participant_id="participant-daily",
        plan_id=updated.plan.id,
    )
    assert min(item.range_start for item in updated_items) == 11
    assert all(item.range_start >= 11 for item in updated_items)


def test_clear_active_and_future_plan_keeps_results_and_stops_attempt(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    initial = _generate(db_path)
    plans = PlanRepository(db_path)
    today_item, _ = plans.list_items(
        participant_id=participant_id, plan_id=initial.plan.id
    )
    now = datetime(2026, 12, 15, 10, 5, tzinfo=JST)
    record = StudyResultService(db_path=db_path).record(
        participant_id=participant_id,
        plan_item_id=today_item.id,
        status=StudyResultStatus.COMPLETED,
        now=now,
    )
    generation = PlanGenerationApplicationService(db_path=db_path)
    future = generation.generate(
        participant_id=participant_id,
        operation_type=PlanOperationType.REPLAN_TOMORROW,
        now=now,
    )
    attempts = PlanGenerationAttemptRepository(db_path)
    running = attempts.start(
        participant_id=participant_id,
        operation_type=PlanOperationType.REPLAN_NOW,
        now=now,
        stale_after=timedelta(minutes=10),
    )
    status_service = PlanVersionStatusService(db_path)
    assert (
        status_service.get_status(participant_id=participant_id, now=now).next_plan
        == future.plan
    )
    previous_plans = plans.list_by_participant(participant_id)

    assert plans.clear_plans(participant_id=participant_id, now=now)
    assert not plans.clear_plans(participant_id=participant_id, now=now)

    for time in (now, now + timedelta(days=1)):
        status = status_service.get_status(participant_id=participant_id, now=time)
        assert status.active_plan is None
        assert status.next_plan is None
    assert (
        attempts.get_by_id(participant_id, running.id).status == AttemptStatus.ABANDONED
    )
    assert plans.list_by_participant(participant_id) == previous_plans
    assert (
        StudyResultRepository(db_path).get_by_plan_item(
            participant_id=participant_id,
            plan_item_id=today_item.id,
        )
        == record
    )

    replacement = generation.generate(
        participant_id=participant_id,
        operation_type=PlanOperationType.INITIAL,
        now=now,
    )
    new_items = plans.list_items(
        participant_id=participant_id, plan_id=replacement.plan.id
    )
    assert replacement.plan.version_no == future.plan.version_no + 1
    assert min(item.range_start for item in new_items) == record.actual_end_position + 1


def test_plan_page_can_clear_a_plan_with_unrecorded_work(
    tmp_path, monkeypatch
):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    _generate(db_path)
    now = datetime(2026, 12, 15, 10, 5, tzinfo=JST)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "pages" / "02_plan.py"
    )
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    app.button(key="review-plan").click().run()
    assert not next(button for button in app.button if button.label == "そのまま計画を作り直す").disabled
    assert any(widget.label == "記録し忘れた勉強はありますか？" for widget in app.multiselect)
    assert not app.error
    assert not app.toast
    app.button(key="clear-study-plans").click().run()

    assert not app.exception
    assert [message.value for message in app.toast] == ["学習計画をクリアしました。"]
    assert app.toast[0].icon == ":material/check_circle:"
    app.run()
    assert not app.toast
    next(
        button for button in app.button if button.label == "計画を作成する"
    ).click().run()
    assert not app.exception
    assert [message.value for message in app.toast] == ["新しい学習計画を作成しました"]
    app.run()
    assert not app.toast


def test_first_plan_is_active_immediately_at_non_grid_time(tmp_path, monkeypatch):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    now = datetime(2026, 12, 15, 10, 1, tzinfo=JST)
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    next(button for button in app.button if button.label == "計画を作成する").click().run()

    assert not app.exception
    assert not app.error
    assert [message.value for message in app.toast] == ["新しい学習計画を作成しました"]
    assert "現在の学習計画" in {heading.value for heading in app.subheader}
    assert "7日間の予定" in {heading.value for heading in app.subheader}
    status = PlanVersionStatusService(db_path).get_status(participant_id=participant_id, now=now)
    assert status.active_plan is not None and status.active_plan.effective_from == now
    assert status.next_plan is None
    assert app.button(key="plan-return-home").label == "今日の勉強を始める"
    app.run()
    assert not app.exception and not app.toast


def test_goal_decision_keeps_warning_until_plan_is_created(tmp_path, monkeypatch):
    db_path = _database(tmp_path, PlanningTimeMode.DETAILED)
    participant_id = "participant-daily"
    now = datetime(2026, 12, 15, 10, 0, tzinfo=JST)
    (target,) = StudyTargetRepository(db_path).list_active_by_participant(participant_id)
    GoalRepository(db_path).create(
        Goal(
            id=0, participant_id=participant_id, study_target_id=target.id,
            goal_type=GoalType.ASSIGNMENT, title="提出", importance=Importance.HIGH,
            deadline_at=now + timedelta(hours=2), ranges=[GoalRange(1, 30)],
        )
    )
    AvailabilityRepository(db_path).replace_available_times(
        participant_id, [AvailableTime(i, 18 * 60, 20 * 60) for i in range(7)]
    )
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    next(button for button in app.button if button.label == "計画を作成する").click().run()
    assert any("すべての期限までに終える計画を作れません" in warning.value for warning in app.warning)
    assert not app.toast
    app.run()
    assert any("すべての期限までに終える計画を作れません" in warning.value for warning in app.warning)
    next(radio for radio in app.radio if "提出" in radio.label).set_value(GoalMode.STRICT)
    next(button for button in app.button if button.label == "計画作成を続ける").click().run()
    assert app.error
    assert not app.toast
    next(radio for radio in app.radio if "提出" in radio.label).set_value(GoalMode.BEST_EFFORT)
    next(button for button in app.button if button.label == "計画作成を続ける").click().run()
    assert not app.error
    assert not app.exception
    assert [message.value for message in app.toast] == ["新しい学習計画を作成しました"]
    app.run()
    assert not app.toast


def test_plan_clear_reports_when_plan_was_already_cleared(tmp_path, monkeypatch):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    _generate(db_path)
    now = datetime(2026, 12, 15, 10, 5, tzinfo=JST)
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = "participant-daily"
    app.run()

    original_clear = PlanRepository.clear_plans

    def clear_after_another_session(self, **kwargs):
        assert original_clear(self, **kwargs)
        return original_clear(self, **kwargs)

    monkeypatch.setattr(PlanRepository, "clear_plans", clear_after_another_session)
    app.button(key="clear-study-plans").click().run()
    assert not app.error
    assert not app.exception
    (toast,) = app.toast
    assert toast.value == "クリアできる学習計画はありません。"
    assert toast.icon == ":material/info:"
    app.run()
    assert not app.toast


@pytest.mark.parametrize("with_pending_replan", [False, True])
def test_replan_for_tomorrow_displays_the_new_plan_and_allows_viewing_the_current_one(tmp_path, monkeypatch, with_pending_replan):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    initial = _generate(db_path)
    now = datetime(2026, 12, 15, 10, 6, tzinfo=JST)
    today_item, _ = PlanRepository(db_path).list_items(participant_id=participant_id, plan_id=initial.plan.id)
    StudyResultService(db_path=db_path).record(
        participant_id=participant_id,
        plan_item_id=today_item.id,
        status=StudyResultStatus.COMPLETED,
        now=now,
    )
    if with_pending_replan:
        early_replan = PlanGenerationApplicationService(db_path=db_path).generate(
            participant_id=participant_id, operation_type=PlanOperationType.REPLAN_NOW, now=now
        )
        assert early_replan.succeeded
    StudyTargetRepository(db_path).create(StudyTarget(0, participant_id, StudyTargetKind.THEME, "新しい英語予習"))
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    app.button(key="review-plan").click().run()
    next(radio for radio in app.radio if radio.label == "新しい計画をいつから使いますか？").set_value(
        PlanOperationType.REPLAN_TOMORROW
    ).run()
    next(button for button in app.button if button.label == "そのまま計画を作り直す").click().run()

    assert not app.exception
    assert not app.error
    assert [message.value for message in app.toast] == ["新しい学習計画を作成しました"]
    status = PlanVersionStatusService(db_path).get_status(participant_id=participant_id, now=now)
    assert status.active_plan is not None and status.active_plan.id == initial.plan.id
    assert status.next_plan is not None
    newest_plan = status.future_plans[-1]
    assert len(status.future_plans) == (2 if with_pending_replan else 1)
    assert newest_plan.version_no == initial.plan.version_no + len(status.future_plans)
    assert newest_plan.effective_from.astimezone(JST).date() == now.date() + timedelta(days=1)
    assert next(radio for radio in app.radio if radio.label == "表示する計画").value == newest_plan.id
    assert any("新しい英語予習｜予定 " in caption.value and "0件" not in caption.value for caption in app.caption)

    if with_pending_replan:
        radio = next(radio for radio in app.radio if radio.label == "表示する計画")
        radio.set_value(status.next_plan.id).run()
        assert not app.exception
        assert next(radio for radio in app.radio if radio.label == "表示する計画").value == status.next_plan.id

    next(radio for radio in app.radio if radio.label == "表示する計画").set_value(initial.plan.id).run()
    assert not app.exception
    assert not app.toast
    assert next(radio for radio in app.radio if radio.label == "表示する計画").value == initial.plan.id
    assert any("対象期間：" in caption.value and "12/15" in caption.value for caption in app.caption)
    assert any("新しい英語予習｜予定 0件" in caption.value and "設定変更前" in caption.value
               and "からの計画に" in caption.value for caption in app.caption)


def test_chat_can_record_partial_progress_and_correct_it_after_clearing(
    tmp_path, monkeypatch
):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    participant_id = "participant-daily"
    initial = _generate(db_path)
    plans = PlanRepository(db_path)
    item, _ = plans.list_items(participant_id=participant_id, plan_id=initial.plan.id)
    results = StudyResultRepository(db_path)
    now = datetime(2026, 12, 15, 10, 5, tzinfo=JST)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.request_advice", lambda **_: "まずは5分だけ取り組もう。")
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    app.sidebar.chat_input[0].set_value("数学ワークを今日中に完了するコツは？").run()
    assert "まずは5分だけ取り組もう。" in [
        message.value for message in app.sidebar.markdown
    ]
    assert (
        results.get_by_plan_item(participant_id=participant_id, plan_item_id=item.id)
        is None
    )

    app.sidebar.chat_input[0].set_value("/途中まで 数学ワーク 5ページまで").run()
    app.sidebar.selectbox[0].select(item.id).run()
    assert app.sidebar.number_input[0].value == 5
    next(
        button for button in app.sidebar.button if button.label == "記録を保存"
    ).click().run()
    assert not app.exception
    result = results.get_by_plan_item(
        participant_id=participant_id, plan_item_id=item.id
    )
    assert result.status is StudyResultStatus.PARTIAL
    assert result.actual_end_position == 5

    plans.clear_plans(participant_id=participant_id, now=now)
    app.sidebar.chat_input[0].set_value("/記録の訂正").run()
    app.sidebar.selectbox[0].select(item.id).run()
    app.sidebar.selectbox[1].select(StudyResultStatus.NOT_DONE).run()
    app.sidebar.checkbox[0].check().run()
    next(
        button for button in app.sidebar.button if button.label == "訂正を保存"
    ).click().run()
    assert not app.exception
    assert not app.error
    result = results.get_by_plan_item(
        participant_id=participant_id, plan_item_id=item.id
    )
    assert result is None


def test_weekly_coverage_summary_includes_later_days_and_selected_version(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from config import Settings

    db_path = tmp_path / "coverage.db"
    run_migrations(db_path)
    pid = "participant-daily"
    now = datetime(2026, 12, 19, 13, 33, tzinfo=JST)
    ParticipantRepository(db_path).create(pid, now)
    ParticipantRepository(db_path).save_time_settings(participant_id=pid, mode=PlanningTimeMode.DETAILED, daily_target_minutes=None)
    repo = StudyTargetRepository(db_path)
    material = repo.create(StudyTarget(id=0, participant_id=pid, kind=StudyTargetKind.MATERIAL,
                                      title="数学リベンジャーズ", unit_type=UnitType.PAGE,
                                      next_position=1, estimated_minutes_per_unit=15,
                                      ranges=[StudyTargetRange(0, 1, 2)]))
    reader, math_id, english = [repo.create(StudyTarget(0, pid, StudyTargetKind.THEME, title))
                                 for title in ("サイドリーダー", "数学予習", "英語予習")]
    AvailabilityRepository(db_path).replace_available_times(pid, [AvailableTime(day, 18 * 60, 18 * 60 + 30)
                                                               for day in (5, 6, 0, 1)])
    def parse(**kwargs):
        payload = json.loads(kwargs["input"])
        by_target = {target: next(c for c in payload["candidates"] if c["target_id"] == target)
                     for target in (material, reader, math_id, english)}
        rows = [dict(day=payload["days"][i], candidate_id=c["id"], study_target_id=target,
                     amount=2 if target == material else 30, reason="balance", review_minutes=0,
                     review_from=None, break_before_minutes=0)
                for i, (target, c) in enumerate(by_target.items())]
        return SimpleNamespace(status="completed", output_parsed={"allocations": rows}, id="mock-coverage")
    monkeypatch.setattr("services.plan_generation_pipeline_service.get_settings", lambda: Settings("mock", "mock-model", 1, 1))
    monkeypatch.setattr("services.plan_generation_pipeline_service.OpenAI", lambda **kw: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    plan = PlanGenerationApplicationService(db_path=db_path).generate(participant_id=pid, operation_type=PlanOperationType.INITIAL, now=now).plan
    rows = PlanRepository(db_path).list_items(participant_id=pid, plan_id=plan.id)
    assert {i.study_target_id for i in rows} == {material, reader, math_id, english}
    assert {i.study_target_id for i in rows if i.start_at.astimezone(JST).date() <= now.date() + timedelta(days=1)} == {material, reader}
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = pid
    app.run()
    assert not app.exception and not app.error
    assert "現在の学習計画" in {heading.value for heading in app.subheader}
    captions = {c.value for c in app.caption}
    assert "数学リベンジャーズ｜予定 1件（12/19）" in captions
    assert "サイドリーダー｜予定 1件（12/20）・次の予定 12/20" in captions
    assert "数学予習｜予定 1件（12/21）・次の予定 12/21" in captions
    assert "英語予習｜予定 1件（12/22）・次の予定 12/22" in captions
    assert any(c.startswith("対象期間") for c in captions)


def test_generation_coverage_error_names_missing_target_without_claiming_existing_plan(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from config import Settings

    db_path = _database(tmp_path, PlanningTimeMode.DETAILED)
    pid = "participant-daily"
    (target,) = StudyTargetRepository(db_path).list_active_by_participant(pid)
    # 30 units at 3 minutes require a single minimum 10-minute session;
    # a second target cannot fit into the sole 10-minute free slot.
    StudyTargetRepository(db_path).create(StudyTarget(0, pid, StudyTargetKind.THEME, "英語予習"))
    now = datetime(2026, 12, 15, 10, tzinfo=JST)
    AvailabilityRepository(db_path).replace_available_times(pid, [AvailableTime(now.weekday(), 18*60, 18*60+10)])
    def parse(**kwargs):
        payload = json.loads(kwargs["input"])
        first = next(c for c in payload["candidates"] if c["target_id"] == target.id)
        return SimpleNamespace(status="completed", id="mock-omission", output_parsed={"allocations": [dict(
            day=payload["days"][0], candidate_id=first["id"], study_target_id=target.id, amount=1,
            reason="balance", review_minutes=0, review_from=None, break_before_minutes=0,
        )]})
    monkeypatch.setattr("services.plan_generation_pipeline_service.get_settings", lambda: Settings("mock", "mock-model", 1, 1))
    monkeypatch.setattr("services.plan_generation_pipeline_service.OpenAI", lambda **kw: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    # Simulate a user reaching generation despite a previous capacity preview.
    from services.plan_generation_pipeline_service import PlanPreflight
    monkeypatch.setattr(PlanGenerationApplicationService, "preview", lambda *args, **kwargs: PlanPreflight())
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    monkeypatch.setattr("ui.chat.now_jst", lambda: now)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = pid
    app.run()
    next(button for button in app.button if button.label == "計画を作成する").click().run()
    assert not app.exception
    assert any("英語予習" in e.value and "勉強できる時間" in e.value for e in app.error)
    assert all("保持しています" not in e.value for e in app.error)
    assert not PlanRepository(db_path).list_by_participant(pid)
    app.run()
    assert any("英語予習" in e.value for e in app.error)


def test_plan_uses_only_adopted_reflection_method_and_removes_it_after_deletion(tmp_path, monkeypatch):
    from ai.day_planning_models import DayPlanningOutput
    from ai.planning_generator import PlanningGenerator
    from repositories.reflection_repository import ReflectionRepository
    from services.reflection_memory import ReflectionMemory

    db = _database(tmp_path, PlanningTimeMode.UNSPECIFIED)
    owner = "participant-daily"
    target, = StudyTargetRepository(db).list_by_participant(owner)
    memory = ReflectionMemory(db, owner)
    assert memory.set_preference(True, expected=0)
    method = "例題を見てから新しい範囲を始める"
    with transaction(db) as conn:
        conn.execute("INSERT INTO reflection_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (owner, "reflection", "2026-12-14", method, target.id, 1, "2026-12-14T10:00:00Z"))
        insight_id = conn.execute("""INSERT INTO reflection_insights
            (participant_id, session_id, target_id, content, updated_at) VALUES (?, ?, ?, ?, ?)""",
            (owner, "reflection", target.id, method, "2026-12-14T10:00:00Z")).lastrowid
    original = PlanningGenerator.generate_days

    def choose(self, payload, *, correction_feedback=None):
        assert payload["reflection_methods"] == [{"id": insight_id, "target_id": target.id, "text": method}]
        output: DayPlanningOutput = original(self, payload, correction_feedback=correction_feedback)
        output.allocations[0].reflection_method_id = insight_id
        return output

    monkeypatch.setattr(PlanningGenerator, "generate_days", choose)
    result = _generate(db)
    assert result.succeeded
    items = PlanRepository(db).list_items(participant_id=owner, plan_id=result.plan.id)
    methods = ReflectionRepository(db)
    assert methods.plan_methods(owner, result.plan.id) == {items[0].id: method}
    assert methods.plan_methods("other-owner", result.plan.id) == {}
    assert sum(item.planned_minutes for item in items) == 90
    _, saved = memory.list_saved()
    assert memory.delete(saved[0])
    assert methods.plan_methods(owner, result.plan.id) == {}
    assert PlanRepository(db).list_items(participant_id=owner, plan_id=result.plan.id) == items
