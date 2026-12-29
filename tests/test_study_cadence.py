from dataclasses import replace
from datetime import timedelta

import pytest

from ai.errors import AIOutputInvalidError
from domain.enums import Importance, PlanningTimeMode, PlanOperationType, StudyResultStatus, StudyTargetKind
from domain.models import LearningPolicy, StudyTarget, StudyTargetRange
from domain.plan_item_grouping import plan_item_study_date
from domain.study_cadence import StudyCadence, StudyFrequency, StudyPattern
from planning.study_sessions import session_windows
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_target_repository import StudyTargetRepository
from repositories.study_result_repository import StudyResultRepository
from services.study_target_archive_service import StudyTargetArchiveService
from services.plan_generation_application_service import PlanGenerationApplicationService
from services.plan_version_status_service import PlanVersionStatusService
from services.remaining_study_service import RemainingStudyService
from services.study_result_service import StudyResultService
from services.study_target_settings_service import StudyTargetSettingsService
from test_ai_day_planning import NOW, PID, generate, items, mock_sdk, row, setup


def _replace_work(db, old_id, target):
    from db.connection import transaction

    with transaction(db) as connection:
        connection.execute("DELETE FROM study_targets WHERE participant_id = ? AND id = ?", (PID, old_id))
    return StudyTargetRepository(db).create(target)


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_one_test_correction_is_one_session_and_can_be_finished(tmp_path, monkeypatch, mode):
    db, original = setup(tmp_path, mode, deadline=False)
    target = _replace_work(db, original, StudyTarget(
        0, PID, StudyTargetKind.THEME, "テスト直し", cadence=StudyCadence(StudyPattern.FINISH),
    ))
    now = NOW.replace(minute=1)

    def decide(payload):
        [candidate] = payload["candidates"]
        assert candidate["session_required"]
        assert candidate["target_id"] == target
        if mode == PlanningTimeMode.UNSPECIFIED:
            assert payload["free_slots"] == [] and payload["study_target_minutes_by_day"] == {}
        return {"allocations": [row(payload, candidate, 0, 20)]}

    calls = mock_sdk(monkeypatch, decide)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=now,
    ).plan
    [item] = items(db, plan)
    assert plan.effective_from == now
    assert item.start_at is None or item.start_at >= now
    assert len(calls) == 1
    study = StudyResultService(db_path=db)
    results_at = item.end_at or now
    study.record(participant_id=PID, plan_item_id=item.id, status=StudyResultStatus.COMPLETED, now=results_at)
    repository = StudyTargetRepository(db)
    assert not repository.get_by_id(PID, target).completed_at

    continuation = RemainingStudyService(db)
    change = continuation.propose(participant_id=PID, item_id=item.id, now=results_at, continue_target=True)
    assert items(db, plan) == [item]
    [next_item] = continuation.approve(participant_id=PID, change=change, now=results_at)
    assert plan_item_study_date(next_item) > plan_item_study_date(item)

    settings = StudyTargetSettingsService(db)
    pending = settings.pending_completion_items(PID, target, results_at)
    assert pending == (next_item.id,)
    settings.set_finished(PID, target, now=results_at, expected_pending=pending, finished=True, result_item_id=item.id)
    assert repository.get_by_id(PID, target).completed_at
    assert next(entry for entry in items(db, plan) if entry.id == next_item.id).is_cancelled
    study.correct(participant_id=PID, plan_item_id=item.id, status=StudyResultStatus.NOT_DONE, now=results_at, retract=True)
    assert not repository.get_by_id(PID, target).completed_at
    assert StudyResultRepository(db).get_by_plan_item(participant_id=PID, plan_item_id=item.id) is None


@pytest.mark.parametrize("mode", [PlanningTimeMode.UNSPECIFIED, PlanningTimeMode.DETAILED])
def test_repeat_range_never_includes_gap_and_next_cycle_uses_recorded_progress(tmp_path, monkeypatch, mode):
    db, target_id = setup(tmp_path, mode, deadline=False, units=2)
    repo = StudyTargetRepository(db)
    original = repo.get_by_id(PID, target_id)
    target = _replace_work(db, target_id, replace(
        original, id=0, ranges=[StudyTargetRange(0, 1, 2), StudyTargetRange(1, 10, 10)],
        cadence=StudyCadence(StudyPattern.REPEAT, StudyFrequency.WEEKDAYS, weekdays=(1, 3)),
    ))

    def decide(payload):
        candidates = payload["candidates"]
        first, gap_end, next_cycle = candidates[:3]
        return {"allocations": [
            row(payload, first, 0), row(payload, gap_end, 0), row(payload, next_cycle, 2, amount=1),
        ]}

    mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    first, gap_end, next_cycle = items(db, plan)
    assert [(i.range_start, i.range_end, i.study_cycle) for i in (first, gap_end, next_cycle)] == [
        (1, 2, 1), (10, 10, 1), (1, 1, 2),
    ]
    for item in (first, gap_end):
        StudyResultService(db_path=db).record(participant_id=PID, plan_item_id=item.id,
                                             status=StudyResultStatus.COMPLETED, now=item.end_at or NOW)
    assert repo.get_by_id(PID, target).next_position == 1

    def later(payload):
        first = payload["candidates"][0]
        assert (first["range_start"], first["study_cycle"]) == (1, 2)
        return {"allocations": [row(payload, first, 1, 1), row(payload, first, 6, 1)]}

    mock_sdk(monkeypatch, later)
    outcome = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=NOW.replace(hour=22),
    )
    assert outcome.succeeded
    assert [(item.range_start, item.study_cycle) for item in items(db, outcome.plan)] == [(1, 2), (2, 2)]


def test_ai_omits_required_weekday_and_retains_current_plan(tmp_path, monkeypatch):
    db, original = setup(tmp_path, PlanningTimeMode.UNSPECIFIED, deadline=False)
    mock_sdk(monkeypatch, lambda payload: {"allocations": payload["reference_allocations"]})
    previous = generate(db).plan
    StudyTargetArchiveService(db).archive_study_target(
        participant_id=PID, study_target_id=original,
        expected_version=ParticipantRepository(db).get_planning_data_version(PID),
    )
    StudyTargetRepository(db).create(StudyTarget(
        0, PID, StudyTargetKind.THEME, "リスニング",
        cadence=StudyCadence(StudyPattern.REPEAT, StudyFrequency.WEEKDAYS, weekdays=(1, 3)),
    ))
    calls = mock_sdk(monkeypatch, lambda payload: {"allocations": [row(payload, payload["candidates"][0], 0, 10)]})
    with pytest.raises(AIOutputInvalidError):
        generate(db, PlanOperationType.REPLAN_NOW)
    assert len(calls) == 2
    assert [plan.id for plan in PlanRepository(db).list_by_participant(PID)] == [previous.id]


def test_renaming_does_not_change_planning_version(tmp_path):
    db, target_id = setup(tmp_path, PlanningTimeMode.UNSPECIFIED, deadline=False)
    participants = ParticipantRepository(db)
    version = participants.get_planning_data_version(PID)
    service = StudyTargetSettingsService(db)
    service.update_settings(
        participant_id=PID, study_target_id=target_id, title="英単語の練習", note=None,
        deadline_date=None, estimated_minutes_per_unit=5, policy=LearningPolicy(target_id, "", Importance.MEDIUM),
        expected_version=version,
    )
    assert participants.get_planning_data_version(PID) == version
    assert StudyTargetRepository(db).get_by_id(PID, target_id).title == "英単語の練習"


def test_weekly_frequency_credits_work_in_the_same_jst_week():
    target = StudyTarget(1, PID, StudyTargetKind.THEME, "リスニング",
                         cadence=StudyCadence(StudyPattern.REPEAT, StudyFrequency.WEEKLY, count=3))
    tuesday = NOW.date()
    days = tuple(tuesday + timedelta(days=i) for i in range(7))
    monday = tuesday - timedelta(days=1)
    current, following = session_windows(target, days, {monday, tuesday}, set(days))
    assert current.count == 1 and current.days == days[1:6]
    assert following.count == 1 and following.days == days[6:]


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_replan_keeps_an_unrecorded_prefix_and_skips_only_the_selected_range(tmp_path, monkeypatch, mode):
    db, target = setup(tmp_path, mode, deadline=False, units=6)

    def initial(payload):
        rows = payload["candidates"]
        if len(rows) == 1:
            return {"allocations": [row(payload, rows[0], 0, 2), row(payload, rows[0], 1, 2),
                                    row(payload, rows[0], 2, 2)]}
        raise AssertionError("The six-unit task should be offered as one divisible candidate")

    mock_sdk(monkeypatch, initial)
    plan = generate(db).plan
    first, second, third = items(db, plan)
    now = NOW + timedelta(days=1, hours=11)
    study = StudyResultService(db_path=db)
    version = ParticipantRepository(db).get_planning_data_version(PID)
    study.record_replan_completions(participant_id=PID, selected=(second,), now=now, expected_state=(version, plan.id))
    records = StudyResultRepository(db).list_plan_results(participant_id=PID, plan_id=plan.id)
    assert set(records) == {second.id}
    assert StudyTargetRepository(db).get_by_id(PID, target).independently_completed == ((3, 4),)

    def replan(payload):
        candidates = payload["candidates"]
        return {"allocations": [row(payload, candidate, index) for index, candidate in enumerate(candidates)]}

    mock_sdk(monkeypatch, replan)
    next_plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now,
    ).plan
    assert [(item.range_start, item.range_end) for item in items(db, next_plan)] == [
        (first.range_start, first.range_end), (third.range_start, third.range_end),
    ]


def test_initial_daily_frequency_starts_tomorrow_after_todays_slots_end(tmp_path, monkeypatch):
    db, original = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False)
    _replace_work(db, original, StudyTarget(
        0, PID, StudyTargetKind.THEME, "リスニング",
        cadence=StudyCadence(StudyPattern.REPEAT, StudyFrequency.DAILY),
    ))
    now = NOW.replace(hour=22)

    def decide(payload):
        assert len(payload["candidates"]) == 6
        return {"allocations": [row(payload, candidate, index, 10)
                                for index, candidate in enumerate(payload["candidates"], start=1)]}

    mock_sdk(monkeypatch, decide)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=now,
    ).plan
    assert plan.effective_from == now
    assert min(map(plan_item_study_date, items(db, plan))) == now.date() + timedelta(days=1)


def test_new_result_prevents_a_stale_future_session_plan_from_activating(tmp_path, monkeypatch):
    db, original = setup(tmp_path, PlanningTimeMode.UNSPECIFIED, deadline=False)
    _replace_work(db, original, StudyTarget(
        0, PID, StudyTargetKind.THEME, "テスト直し", cadence=StudyCadence(StudyPattern.FINISH),
    ))
    mock_sdk(monkeypatch, lambda payload: {"allocations": [row(payload, payload["candidates"][0], 0, 10)]})
    active = generate(db).plan
    [current] = items(db, active)
    now = NOW + timedelta(hours=1)
    pending = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now,
    ).plan
    status = PlanVersionStatusService(db)
    assert status.get_status(participant_id=PID, now=now).next_plan == pending
    StudyResultService(db_path=db).record(
        participant_id=PID, plan_item_id=current.id, status=StudyResultStatus.COMPLETED, now=now,
    )
    updated = status.get_status(participant_id=PID, now=now)
    assert updated.next_plan is None and updated.active_plan == active and updated.unreflected_changes
    assert pending in PlanRepository(db).list_by_participant(PID, include_cleared=True)
    assert status.get_status(participant_id=PID, now=pending.effective_from).active_plan == active
