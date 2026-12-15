from datetime import datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from db.connection import connect, transaction
from domain.enums import (
    AttemptStatus,
    PlanItemOrigin,
    PlanningTimeMode,
    PlanOperationType,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.models import StudyTarget, StudyTargetRange
from domain.time_rules import JST
from planning.replan_rules import UserModifiedConflictError
from planning.study_result_errors import MaterialUnrecordedBlockError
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


def test_daily_today_task_blocks_replan_until_result_is_recorded(tmp_path):
    db_path = _database(tmp_path, PlanningTimeMode.DAILY_TARGET, 60)
    initial = _generate(db_path)
    service = PlanGenerationApplicationService(db_path=db_path)

    with pytest.raises(MaterialUnrecordedBlockError):
        service.generate(
            participant_id="participant-daily",
            operation_type=PlanOperationType.REPLAN_TOMORROW,
            now=datetime(2026, 12, 15, 10, 5, tzinfo=JST),
        )

    assert (
        PlanRepository(db_path).list_by_participant("participant-daily")[0].id
        == initial.plan.id
    )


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

    with pytest.raises(UserModifiedConflictError, match="元の計画は保持"):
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


def test_plan_page_can_clear_a_plan_when_unrecorded_work_blocks_replan(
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

    next(
        button for button in app.button if button.label == "再計画を実行"
    ).click().run()
    assert any("まだ実績が入力されていない" in error.value for error in app.error)
    app.button(key="clear-study-plans").click().run()

    assert not app.exception
    assert any(message.value == "学習計画をクリアしました。" for message in app.success)
    next(
        button for button in app.button if button.label == "学習計画を作成する"
    ).click().run()
    assert not app.exception
    assert any(message.value == "学習計画を作成しました。" for message in app.success)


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
    monkeypatch.setattr("ui.chat._respond_to_ai", lambda _: "まずは5分だけ取り組もう。")
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_string(
        "from ui.chat import render_chat\n"
        "from ui.runtime import get_db_path\n"
        'render_chat(participant_id="participant-daily", db_path=get_db_path())'
    ).run()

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
    assert result.status is StudyResultStatus.NOT_DONE
