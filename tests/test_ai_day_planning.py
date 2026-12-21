import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import mock_workload_allocations
from openai import APITimeoutError

from ai.errors import (
    AIGenerationError,
    AIOutputInvalidError,
    AITargetCoverageError,
    PlanningDataChangedError,
)
from config import Settings
from db.connection import connect, transaction
from domain.enums import (
    GoalType,
    Importance,
    PlanningTimeMode,
    PlanOperationType,
    StudyTargetKind,
    UnitType,
)
from domain.models import AvailableTime, Goal, GoalRange, StudyTarget, StudyTargetRange
from domain.time_rules import JST, to_db_utc, to_jst
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_target_repository import StudyTargetRepository
from scripts.migrate import run_migrations
from services.plan_generation_application_service import (
    PlanGenerationApplicationService,
)
from services.plan_version_status_service import PlanVersionStatusService
from ui.chat_plan_reason import reason_reply

NOW = datetime(2026, 12, 15, 10, tzinfo=JST)
PID = "learner"


def setup(
    tmp_path, mode, *, deadline=True, unit_minutes=5, units=12, target_minutes=60
):
    db = tmp_path / "test.db"
    run_migrations(db)
    participants = ParticipantRepository(db)
    participants.create(PID, NOW)
    participants.save_time_settings(
        participant_id=PID,
        mode=mode,
        daily_target_minutes=target_minutes
        if mode == PlanningTimeMode.DAILY_TARGET
        else None,
    )
    target_id = StudyTargetRepository(db).create(
        StudyTarget(
            id=0,
            participant_id=PID,
            title="英単語",
            kind=StudyTargetKind.MATERIAL,
            unit_type=UnitType.PAGE,
            next_position=1,
            estimated_minutes_per_unit=unit_minutes,
            ranges=[StudyTargetRange(0, 1, units)],
        )
    )
    if deadline:
        GoalRepository(db).create(
            Goal(
                id=0,
                participant_id=PID,
                study_target_id=target_id,
                title="提出",
                goal_type=GoalType.ASSIGNMENT,
                importance=Importance.HIGH,
                deadline_at=NOW.replace(hour=0) + timedelta(days=4),
                deadline_is_date_only=True,
                ranges=[GoalRange(1, units)],
            )
        )
    if mode == PlanningTimeMode.DETAILED:
        AvailabilityRepository(db).replace_available_times(
            PID, [AvailableTime(i, 18 * 60, 20 * 60) for i in range(7)]
        )
    return db, target_id


def mock_sdk(monkeypatch, decide):
    calls = []

    def parse(**kwargs):
        payload = json.loads(kwargs["input"])
        calls.append(payload)
        return SimpleNamespace(
            id="mock-id", status="completed", output_parsed=decide(payload)
        )

    monkeypatch.setattr(
        "services.plan_generation_pipeline_service.get_settings",
        lambda: Settings("mock", "mock-model", 1, 1),
    )
    monkeypatch.setattr(
        "services.plan_generation_pipeline_service.OpenAI",
        lambda **kw: SimpleNamespace(responses=SimpleNamespace(parse=parse)),
    )
    return calls


def row(payload, c, day, amount=None, review=0, reference=None, break_before=0):
    return dict(
        day=payload["days"][day],
        candidate_id=c["id"],
        study_target_id=c["target_id"],
        amount=c["amount"] if amount is None else amount,
        reason="deadline" if c["actual_deadline"] else "balance",
        review_minutes=review,
        review_from=reference,
        break_before_minutes=break_before,
    )


def generate(db, op=PlanOperationType.INITIAL):
    return PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=op, now=NOW
    )


def items(db, plan):
    return PlanRepository(db).list_items(participant_id=PID, plan_id=plan.id)


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_actual_api_boundary_controls_saved_days_and_amount(
    tmp_path, monkeypatch, mode
):
    db, target = setup(tmp_path, mode)
    offset = 0

    def decide(payload):
        candidates = payload["candidates"]
        if mode == PlanningTimeMode.DETAILED:
            assert all(c["required"] for c in candidates)
            if offset:
                a, b = candidates
                return {
                    "allocations": [
                        row(payload, a, 1, 2),
                        row(payload, a, 2, a["amount"] - 2),
                        row(payload, b, 2),
                    ]
                }
            return {
                "allocations": [row(payload, c, i) for i, c in enumerate(candidates)]
            }
        (c,) = candidates
        amount = 4 if offset == 0 else 8
        return {
            "allocations": [
                row(payload, c, offset, amount),
                row(payload, c, offset + 1, 12 - amount),
            ]
        }

    calls = mock_sdk(monkeypatch, decide)
    first = generate(db).plan
    offset = 1
    second = generate(db).plan
    assert len(calls) == 2
    a, b = items(db, first), items(db, second)

    def day(item):
        return item.study_date or item.start_at.astimezone(JST).date()

    assert day(a[0]) + timedelta(days=1) == day(b[0])
    assert sum(i.planned_minutes for i in a) == sum(i.planned_minutes for i in b) == 60
    if mode == PlanningTimeMode.DETAILED:
        assert (a[0].range_end, b[0].range_end) == (6, 2)
    else:
        assert (a[0].range_end, b[0].range_end) == (4, 8)
    reasons = PlanRepository(db).list_item_reasons(
        participant_id=PID, plan_id=second.id
    )
    assert len(reasons) == len(b)
    assert all("締切" in s or "まで" in s for s in reasons.values())
    with connect(db) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM ai_interactions WHERE request_status='RESPONDED' AND status='SUCCEEDED'"
            ).fetchone()[0]
            == 2
        )


@pytest.mark.parametrize("failure", ["bad_id", "empty", "timeout", "changed", "manual"])
def test_failure_preserves_previous_version_and_bounds_retry(
    tmp_path, monkeypatch, failure
):
    db, target = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    calls = mock_sdk(
        monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 2)]}
    )
    old = generate(db).plan

    def decide(p):
        candidate = p["candidates"][0]
        value = row(p, candidate, 2)
        if failure == "bad_id":
            value["study_target_id"] = 999
        elif failure == "empty":
            return None
        elif failure == "timeout":
            import httpx2

            raise APITimeoutError(
                request=httpx2.Request("POST", "https://example.invalid")
            )
        elif failure == "changed":
            ParticipantRepository(db).save_time_settings(
                participant_id=PID,
                mode=PlanningTimeMode.DAILY_TARGET,
                daily_target_minutes=90,
            )
        elif failure == "manual":
            with transaction(db) as connection:
                connection.execute(
                    "UPDATE plan_items SET sequence_in_day=1 WHERE plan_id=?", (old.id,)
                )
        return {"allocations": [value]}

    calls = mock_sdk(monkeypatch, decide)
    with pytest.raises((AIGenerationError, PlanningDataChangedError)):
        generate(db, PlanOperationType.REPLAN_TOMORROW)
    assert len(calls) == (2 if failure in {"bad_id", "empty"} else 1)
    assert [p.id for p in PlanRepository(db).list_by_participant(PID)] == [old.id]
    with connect(db) as conn:
        assert (
            conn.execute(
                "SELECT status FROM plan_generation_attempts ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            == "FAILED"
        )


def test_review_is_time_only_and_chat_reads_saved_reason(tmp_path, monkeypatch):
    db, target = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    calls = mock_sdk(
        monkeypatch,
        lambda p: {
            "allocations": [
                row(p, p["candidates"][0], 0, 6),
                row(p, p["candidates"][0], 1, 6, 5, p["candidates"][0]["id"]),
            ]
        },
    )
    plan = generate(db).plan
    a, b = items(db, plan)
    assert (a.range_start, a.range_end, b.range_start, b.range_end) == (1, 6, 7, 12)
    assert b.planned_minutes == 35 and "学習済みなら" in b.work_description
    status = PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW)
    targets = {t.id: t for t in StudyTargetRepository(db).list_by_participant(PID)}
    answer, _ = reason_reply(
        message="なんで水曜に英単語なの？",
        participant_id=PID,
        db_path=db,
        status=status,
        targets=targets,
        today=NOW.date(),
    )
    assert "思い出す" in answer
    with transaction(db) as conn:
        conn.execute(
            "UPDATE plan_items SET is_cancelled=1, cancelled_at=? WHERE id=?",
            (to_db_utc(NOW), b.id),
        )
    answer, _ = reason_reply(
        message="なんで水曜に英単語なの？",
        participant_id=PID,
        db_path=db,
        status=status,
        targets=targets,
        today=NOW.date(),
    )
    assert "取り消" in answer
    assert len(calls) == 1


def test_goal_decision_wait_skips_api(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED)
    AvailabilityRepository(db).replace_available_times(PID, [])
    calls = mock_sdk(monkeypatch, lambda p: pytest.fail("must not call API"))
    result = generate(db)
    assert result.awaiting_goal_decision
    assert not calls


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_checkpoint_resume_reuses_verified_output(tmp_path, monkeypatch, mode):
    db, _ = setup(tmp_path, mode)
    calls = mock_sdk(
        monkeypatch,
        lambda p: {
            "allocations": [row(p, c, i) for i, c in enumerate(p["candidates"])]
        },
    )
    method = (
        "save_generated_plan_atomic"
        if mode == PlanningTimeMode.DETAILED
        else "save_generated_daily_plan_atomic"
    )
    original = getattr(PlanRepository, method)

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted()

    monkeypatch.setattr(PlanRepository, method, interrupt)
    with pytest.raises(Interrupted):
        generate(db)
    attempt = PlanGenerationApplicationService(db_path=db).get_active_attempt(
        participant_id=PID
    )
    assert attempt.stage.value == "SCHEDULING"
    monkeypatch.setattr(PlanRepository, method, original)
    service = PlanGenerationApplicationService(db_path=db)
    result = service.resume_scheduling(
        participant_id=PID, attempt_id=attempt.id, now=NOW
    )
    repeated = service.resume_scheduling(
        participant_id=PID, attempt_id=attempt.id, now=NOW
    )
    assert result.plan.id == repeated.plan.id
    assert len(calls) == 1
    assert len(PlanRepository(db).list_by_participant(PID)) == 1


@pytest.mark.parametrize(
    "required,unit,units,target_minutes,accepted",
    [
        (True, 5, 12, 10, True),  # four days, 60 minutes required; minimum excess 20
        (False, 5, 12, 10, False),  # optional work cannot exceed target
        (
            True,
            6,
            5,
            10,
            True,
        ),  # four days, indivisible sixth minute makes 2 minutes excess unavoidable
    ],
)
def test_daily_target_required_minimal_overload(
    tmp_path, monkeypatch, required, unit, units, target_minutes, accepted
):
    db, _ = setup(
        tmp_path,
        PlanningTimeMode.DAILY_TARGET,
        deadline=required,
        unit_minutes=unit,
        units=units,
        target_minutes=target_minutes,
    )

    def decide(p):
        (c,) = p["candidates"]
        amounts = [3, 3, 3, 3] if units == 12 else [2, 1, 1, 1]
        return {
            "allocations": [row(p, c, i, amount) for i, amount in enumerate(amounts)]
        }

    calls = mock_sdk(monkeypatch, decide)
    if accepted:
        plan = generate(db).plan
        assert sum(i.planned_minutes for i in items(db, plan)) == unit * units
        assert len(calls) == 1
    else:
        planned = items(db, generate(db).plan)
        assert len(calls) == 2
        assert sum(i.planned_minutes for i in planned) == unit * units
        assert all(sum(i.planned_minutes for i in planned if i.study_date == day) <= target_minutes
                   for day in {i.study_date for i in planned})
        with connect(db) as conn:
            assert conn.execute("SELECT error_type FROM ai_interactions ORDER BY id DESC LIMIT 1").fetchone()[0] == "VALIDATED_REFERENCE_FALLBACK"


def test_detailed_rejects_unavailable_date_then_corrects(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED)
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(1, 18 * 60, 19 * 60), AvailableTime(2, 18 * 60, 19 * 60)]
    )

    def decide(p):
        return {
            "allocations": [
                row(p, c, 2 if not p["correction"] else i)
                for i, c in enumerate(p["candidates"])
            ]
        }

    calls = mock_sdk(monkeypatch, decide)
    result = generate(db)
    assert result.succeeded
    assert len(calls) == 2
    assert [i.start_at.astimezone(JST).date() for i in items(db, result.plan)] == [
        NOW.date(),
        NOW.date() + timedelta(days=1),
    ]
    with connect(db) as conn:
        assert [
            r[0] for r in conn.execute("SELECT status FROM ai_interactions ORDER BY id")
        ] == ["FAILED", "SUCCEEDED"]


def test_standalone_material_deadline_in_detailed_mode(tmp_path, monkeypatch):
    db, target = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False)
    with transaction(db) as connection:
        connection.execute(
            "UPDATE study_targets SET deadline_date='2026-12-16' WHERE id=?", (target,)
        )

    def decide(p):
        assert all(c["required"] for c in p["candidates"])
        assert all(c["actual_deadline"] == "2026-12-16" for c in p["candidates"])
        return {"allocations": [row(p, c, i) for i, c in enumerate(p["candidates"])]}

    mock_sdk(monkeypatch, decide)
    result = generate(db)
    assert sum(i.planned_minutes for i in items(db, result.plan)) == 60


def test_chat_reason_through_existing_chat_input(tmp_path, monkeypatch):
    from pathlib import Path

    from streamlit.testing.v1 import AppTest

    from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID

    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    calls = mock_sdk(
        monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 1)]}
    )
    generate(db)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))
    monkeypatch.setattr("ui.chat.now_jst", lambda: NOW)
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: NOW)
    monkeypatch.setattr(
        "ui.chat.request_advice",
        lambda **_: pytest.fail("reason must not call chat AI"),
    )
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = PID
    app.run()
    app.sidebar.chat_input[0].set_value("なんで水曜に英単語なの？").run()
    assert not app.exception
    assert any("12/18までに必要な作業" in msg.value for msg in app.sidebar.markdown)
    assert len(calls) == 1


def test_explicit_future_version_and_missing_or_changed_reason(tmp_path, monkeypatch):
    db, target = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    mock_sdk(monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 2)]})
    first = generate(db).plan

    def decide(p):
        allocation = row(p, p["candidates"][0], 0)
        allocation["reason"] = "early"
        return {"allocations": [allocation]}

    mock_sdk(monkeypatch, decide)
    second = generate(db, PlanOperationType.REPLAN_TOMORROW).plan
    plans = PlanRepository(db)
    status = PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW)
    targets = {t.id: t for t in StudyTargetRepository(db).list_by_participant(PID)}

    def answer(message):
        return reason_reply(
            message=message,
            participant_id=PID,
            db_path=db,
            status=status,
            targets=targets,
            today=NOW.date(),
        )[0]

    assert "必要な作業" in answer("この計画の理由は？")
    assert "早めに" in answer("明日からの計画の理由は？")
    assert not plans.list_item_reasons(
        participant_id="some-other-participant", plan_id=second.id
    )
    with transaction(db) as conn:
        conn.execute(
            "UPDATE plan_items SET origin='USER_MODIFIED' WHERE plan_id=?", (second.id,)
        )
        conn.execute(
            "DELETE FROM plan_item_reasons WHERE plan_item_id IN (SELECT id FROM plan_items WHERE plan_id=?)",
            (first.id,),
        )
    assert "保存されていない" in answer("この計画の理由は？")
    assert "保存されていない" in answer("明日からの計画の理由は？")


def test_theme_review_time_does_not_increase_required_work_or_actuals(
    tmp_path, monkeypatch
):
    from repositories.study_result_repository import StudyResultRepository

    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False)
    theme_id = StudyTargetRepository(db).create(
        StudyTarget(
            id=0, participant_id=PID, title="英作文", kind=StudyTargetKind.THEME
        )
    )
    GoalRepository(db).create(
        Goal(
            id=0,
            participant_id=PID,
            study_target_id=theme_id,
            goal_type=GoalType.TEST,
            importance=Importance.HIGH,
            title="練習",
            target_minutes=60,
            deadline_at=NOW.replace(hour=0) + timedelta(days=4),
            deadline_is_date_only=True,
        )
    )

    def decide(p):
        required = [c for c in p["candidates"] if c["required"]]
        assert len(required) == 2
        others = [c for c in p["candidates"] if c["target_id"] != theme_id]
        return {
            "allocations": [
                row(p, required[0], 0),
                row(p, required[1], 1, review=5, reference=required[0]["id"]),
                *[row(p, c, i + 2) for i, c in enumerate(others)],
            ]
        }

    mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    a, b = [item for item in items(db, plan) if item.study_target_id == theme_id]
    assert a.study_target_id == b.study_target_id == theme_id
    assert b.review_minutes == 5
    assert sum(i.planned_minutes - i.review_minutes for i in (a, b)) == 60
    assert sum(i.planned_minutes for i in (a, b)) == 65
    assert (
        StudyResultRepository(db)
        .sum_theme_actual_minutes_by_target(participant_id=PID)
        .get(theme_id, 0)
        == 0
    )


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_model_controls_same_day_target_order(tmp_path, monkeypatch, mode):
    db, _ = setup(tmp_path, mode, deadline=False, units=4)
    StudyTargetRepository(db).create(
        StudyTarget(
            id=0,
            participant_id=PID,
            kind=StudyTargetKind.MATERIAL,
            title="数学",
            unit_type=UnitType.PAGE,
            next_position=1,
            estimated_minutes_per_unit=5,
            ranges=[StudyTargetRange(0, 1, 4)],
        )
    )
    reverse = False

    def decide(p):
        candidates = p["candidates"]
        return {
            "allocations": [
                row(p, c, 0)
                for c in (list(reversed(candidates)) if reverse else candidates)
            ]
        }

    mock_sdk(monkeypatch, decide)
    first = generate(db).plan
    reverse = True
    second = generate(db).plan
    assert [i.study_target_id for i in items(db, first)] == list(
        reversed([i.study_target_id for i in items(db, second)])
    )


def test_detailed_busy_time_and_midnight_deadline(tmp_path, monkeypatch):
    from domain.models import BusyEvent

    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, unit_minutes=5, units=6)
    availability = AvailabilityRepository(db)
    # Tuesday evening, with only the final half hour available.
    availability.replace_available_times(
        PID, [AvailableTime(NOW.weekday(), 23 * 60, 24 * 60)]
    )
    availability.add_busy_event(
        PID, BusyEvent(NOW.replace(hour=23), NOW.replace(hour=23, minute=30))
    )
    calls = mock_sdk(
        monkeypatch, lambda p: {"allocations": [row(p, c, 0) for c in p["candidates"]]}
    )
    result = generate(db)
    assert result.succeeded
    (item,) = items(db, result.plan)
    assert item.start_at.astimezone(JST) == NOW.replace(hour=23, minute=30)
    assert item.end_at.astimezone(JST) == (NOW + timedelta(days=1)).replace(hour=0)
    assert len(calls) == 1


def test_parallel_attempt_does_not_make_second_api_request(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from planning.attempt_errors import AttemptAlreadyRunningError

    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    entered, release = Event(), Event()

    def decide(p):
        entered.set()
        assert release.wait(5)
        return {"allocations": [row(p, p["candidates"][0], 0)]}

    calls = mock_sdk(monkeypatch, decide)
    with ThreadPoolExecutor(max_workers=2) as executor:
        future = executor.submit(generate, db)
        try:
            assert entered.wait(5)
            with pytest.raises(AttemptAlreadyRunningError):
                generate(db)
        finally:
            release.set()
        assert future.result(timeout=5).succeeded
    assert len(calls) == 1
    assert len(PlanRepository(db).list_by_participant(PID)) == 1


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_empty_work_is_audited_as_skipped_without_calling_api(tmp_path, monkeypatch, mode):
    db, target = setup(tmp_path, mode, deadline=False, units=4)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET next_position=5 WHERE id=?", (target,))
    calls = mock_sdk(monkeypatch, lambda p: pytest.fail("completed work must skip API"))
    result = generate(db)
    assert result.succeeded and not items(db, result.plan)
    assert not PlanRepository(db).uses_reference_allocation(participant_id=PID, plan_id=result.plan.id)
    assert not calls
    with connect(db) as conn:
        assert tuple(
            conn.execute(
                "SELECT status, request_status FROM ai_interactions"
            ).fetchone()
        ) == ("SKIPPED", "SKIPPED")


def test_failure_preserves_both_current_and_future_then_retry_recovers(
    tmp_path, monkeypatch
):
    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    mock_sdk(monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 1)]})
    current = generate(db).plan
    future = generate(db, PlanOperationType.REPLAN_TOMORROW).plan
    def unknown_candidate(p):
        invalid = row(p, p["candidates"][0], 1)
        invalid["candidate_id"] = 999
        return {"allocations": [invalid]}
    calls = mock_sdk(monkeypatch, unknown_candidate)
    with pytest.raises(AIOutputInvalidError):
        generate(db, PlanOperationType.REPLAN_TOMORROW)
    assert len(calls) == 2
    status = PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW)
    assert status.active_plan.id == current.id and status.next_plan.id == future.id
    assert not PlanRepository(db).uses_reference_allocation(participant_id=PID, plan_id=current.id)
    assert not PlanRepository(db).uses_reference_allocation(participant_id=PID, plan_id=future.id)
    mock_sdk(monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 1)]})
    replacement = generate(db, PlanOperationType.REPLAN_TOMORROW).plan
    assert replacement.version_no == future.version_no + 1


def test_configuration_failure_is_distinct_and_never_invokes_api(tmp_path, monkeypatch):
    from config import ConfigurationError

    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)

    def fail():
        raise ConfigurationError("mock config missing")

    monkeypatch.setattr("services.plan_generation_pipeline_service.get_settings", fail)
    monkeypatch.setattr(
        "services.plan_generation_pipeline_service.OpenAI",
        lambda **_: pytest.fail("no API setup"),
    )
    with pytest.raises(AIGenerationError):
        generate(db)
    assert not PlanRepository(db).list_by_participant(PID)
    with connect(db) as conn:
        assert tuple(
            conn.execute(
                "SELECT status, request_status FROM ai_interactions"
            ).fetchone()
        ) == ("FAILED", "CONFIG_ERROR")


@pytest.mark.parametrize("request_status", ["REFUSED", "INCOMPLETE"])
def test_refused_or_incomplete_response_never_saves_plan(
    tmp_path, monkeypatch, request_status
):
    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET)
    calls = []

    def parse(**kwargs):
        calls.append(kwargs["text_format"])
        return SimpleNamespace(
            status="completed" if request_status == "REFUSED" else "incomplete",
            output_parsed=None,
            output=[SimpleNamespace(content=[SimpleNamespace(type="refusal")])],
            id="mock-id",
        )

    monkeypatch.setattr(
        "services.plan_generation_pipeline_service.get_settings",
        lambda: Settings("mock", "mock-model", 2, 1),
    )

    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        return SimpleNamespace(responses=SimpleNamespace(parse=parse))

    monkeypatch.setattr("services.plan_generation_pipeline_service.OpenAI", client)
    with pytest.raises(AIOutputInvalidError):
        generate(db)
    assert len(calls) == 2
    assert not PlanRepository(db).list_by_participant(PID)
    with connect(db) as conn:
        assert all(
            tuple(r) == ("FAILED", request_status)
            for r in conn.execute("SELECT status, request_status FROM ai_interactions")
        )


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_disjoint_material_ranges_follow_registered_order(tmp_path, monkeypatch, mode):
    db, target = setup(tmp_path, mode, deadline=False, units=4)
    with transaction(db) as connection:
        connection.execute(
            "DELETE FROM study_target_ranges WHERE study_target_id=?", (target,)
        )
        connection.executemany(
            "INSERT INTO study_target_ranges(study_target_id, sequence_no, start_position, end_position) VALUES (?,?,?,?)",
            [(target, 0, 10, 11), (target, 1, 2, 3)],
        )
        connection.execute(
            "UPDATE study_targets SET next_position=10 WHERE id=?", (target,)
        )

    def decide(p):
        return {"allocations": [row(p, c, i) for i, c in enumerate(p["candidates"])]}

    mock_sdk(monkeypatch, decide)
    result = generate(db)
    assert [(i.range_start, i.range_end) for i in items(db, result.plan)] == [
        (10, 11),
        (2, 3),
    ]


def test_preflight_direct_deadline_shortage_blocks_ai_and_keeps_old_plan(tmp_path, monkeypatch):
    from services.plan_generation_pipeline_service import SchedulingFailedError

    db, target = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=12, unit_minutes=10)
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": [row(p, c, 1 + i // 2) for i, c in enumerate(p["candidates"])]})
    first = generate(db).plan
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET deadline_date='2026-12-15' WHERE id=?", (target,))
    AvailabilityRepository(db).replace_available_times(PID, [AvailableTime(1, 18 * 60, 19 * 60)])
    service = PlanGenerationApplicationService(db_path=db)
    before = len(calls)
    report = service.preview(participant_id=PID, operation_type=PlanOperationType.REPLAN_NOW, now=NOW)
    assert report.blocked and "120分" in report.messages[0] and "60分" in report.messages[0]
    assert service.get_active_attempt(participant_id=PID) is None
    with pytest.raises(SchedulingFailedError):
        generate(db, PlanOperationType.REPLAN_NOW)
    assert len(calls) == before
    assert PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW).active_plan == first


def test_preflight_detects_fragmentation_with_enough_total_minutes(tmp_path, monkeypatch):
    from services.plan_generation_pipeline_service import SchedulingFailedError

    db, target = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=2, unit_minutes=30)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET deadline_date='2026-12-15' WHERE id=?", (target,))
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(1, 18 * 60 + i * 30, 18 * 60 + i * 30 + 20) for i in range(3)
    ])
    calls = mock_sdk(monkeypatch, lambda _: pytest.fail("AI must not be called"))
    service = PlanGenerationApplicationService(db_path=db)
    report = service.preview(participant_id=PID, operation_type=PlanOperationType.INITIAL, now=NOW)
    assert report.blocked and "連続した空き枠は20分" in report.messages[0]
    with pytest.raises(SchedulingFailedError):
        generate(db)
    assert not calls


@pytest.mark.parametrize("mode", [PlanningTimeMode.DAILY_TARGET, PlanningTimeMode.UNSPECIFIED])
def test_preflight_daily_load_estimates_and_start_date(tmp_path, monkeypatch, mode):
    db, target = setup(tmp_path, mode, deadline=False, units=10, unit_minutes=10, target_minutes=45)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET deadline_date='2026-12-16' WHERE id=?", (target,))
    service = PlanGenerationApplicationService(db_path=db)
    initial = service.preview(participant_id=PID, operation_type=PlanOperationType.INITIAL, now=NOW)
    tomorrow = service.preview(participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=NOW)
    assert not initial.blocked and not tomorrow.blocked
    if mode == PlanningTimeMode.DAILY_TARGET:
        assert "少なくとも10分" in initial.messages[0]
        assert "少なくとも55分" in tomorrow.messages[0]
    else:
        assert initial.messages == tomorrow.messages == ("登録済みの残り作業の所要時間は見積もり100分です。",)
    assert service.get_active_attempt(participant_id=PID) is None
    overdue = service.preview(participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=NOW + timedelta(days=1))
    assert any("期限後の学習" in message for message in overdue.messages)
    assert not overdue.blocked


def test_preflight_overlapping_material_and_competing_theme_deadlines(tmp_path, monkeypatch):
    from domain.enums import GoalMode
    from planning.attempt_errors import DeadlineSelectionInfeasibleError

    db, target = setup(tmp_path, PlanningTimeMode.DETAILED, units=6, unit_minutes=10)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET deadline_date='2026-12-15' WHERE id=?", (target,))
    theme = StudyTargetRepository(db).create(
        StudyTarget(0, PID, StudyTargetKind.THEME, "英作文")
    )
    GoalRepository(db).create(
        Goal(
            id=0, participant_id=PID, study_target_id=theme,
            goal_type=GoalType.TEST, title="英作文練習", importance=Importance.HIGH,
            deadline_at=NOW.replace(hour=0) + timedelta(days=1),
            target_minutes=60, deadline_is_date_only=True,
        )
    )
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(1, 18 * 60, 19 * 60 + 30)]
    )
    # The material's direct deadline and overlapping Goal require the same
    # 60 minutes, while the theme adds another 60 minutes.
    service = PlanGenerationApplicationService(db_path=db)
    def decide(p):
        required = [row(p, c, 0) for c in p["candidates"] if c["required"]]
        optional = next(c for c in p["candidates"] if c["target_id"] == theme)
        return {"allocations": required + [row(p, optional, 0, amount=25, break_before=5)]}
    calls = mock_sdk(monkeypatch, decide)
    report = service.preview(participant_id=PID, operation_type=PlanOperationType.INITIAL, now=NOW)
    assert not report.blocked
    assert any("120分" in message and "あと少なくとも30分" in message for message in report.messages)
    assert not calls
    attempt = generate(db)
    assert attempt.awaiting_goal_decision
    assert not calls
    goals = GoalRepository(db).list_active_by_participant(PID)
    with pytest.raises(DeadlineSelectionInfeasibleError):
        service.continue_after_goal_decision(
            participant_id=PID, attempt_id=attempt.attempt_id,
            goal_modes={goal.id: GoalMode.STRICT for goal in goals}, now=NOW,
        )
    assert not calls
    valid = service.continue_after_goal_decision(
        participant_id=PID, attempt_id=attempt.attempt_id,
        goal_modes={goal.id: GoalMode.BEST_EFFORT if goal.study_target_id == theme else GoalMode.STRICT
                    for goal in goals},
        now=NOW,
    )
    assert valid.succeeded and len(calls) == 1


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_single_subject_allocation_is_retried_when_other_targets_fit(tmp_path, monkeypatch, mode):
    db, material = setup(tmp_path, mode, deadline=False, unit_minutes=15, units=6)
    targets = StudyTargetRepository(db)
    math = targets.create(StudyTarget(0, PID, StudyTargetKind.THEME, "数学予習"))
    english = targets.create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))

    def decide(payload):
        assert set(payload["required_target_ids"]) == {material, math, english}
        return {"allocations": mock_workload_allocations(
            payload, only_targets={math} if not payload["correction"] else None
        )}

    calls = mock_sdk(monkeypatch, decide)
    result = generate(db)
    assert result.succeeded
    assert len(calls) == 2
    assert {item.study_target_id for item in items(db, result.plan)} == {material, math, english}
    assert "omitted study targets" in calls[1]["correction"]



def test_daily_target_smaller_than_one_material_unit_keeps_that_target(tmp_path, monkeypatch):
    db, material = setup(
        tmp_path, PlanningTimeMode.DAILY_TARGET, deadline=False,
        unit_minutes=20, units=3, target_minutes=5,
    )
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "数学予習"))

    def decide(payload):
        assert set(payload["required_target_ids"]) == {material, theme}
        material_work = next(c for c in payload["candidates"] if c["target_id"] == material)
        practice = next(c for c in payload["candidates"] if c["target_id"] == theme)
        if not payload["correction"]:
            return {"allocations": [row(payload, practice, i, 5) for i in range(7)]}
        assert str(material) in payload["correction"]
        return {"allocations": [row(payload, material_work, 0, 1)] + [
            row(payload, practice, i, 5) for i in range(1, 7)
        ]}

    calls = mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert len(calls) == 2
    assert {item.study_target_id for item in planned} == {material, theme}
    assert [item.planned_minutes for item in planned if item.study_target_id == material] == [20]


def test_daily_target_stretches_only_enough_to_cover_all_tasks(tmp_path, monkeypatch):
    db, first = setup(tmp_path, PlanningTimeMode.DAILY_TARGET, deadline=False, units=1, target_minutes=5)
    target_ids = {first}
    for i in range(7):
        target_ids.add(StudyTargetRepository(db).create(StudyTarget(
            id=0, participant_id=PID, kind=StudyTargetKind.MATERIAL, title=f"教材{i}",
            unit_type=UnitType.PAGE, next_position=1, estimated_minutes_per_unit=5,
            ranges=[StudyTargetRange(0, 1, 1)],
        )))

    def decide(payload):
        assert set(payload["required_target_ids"]) == target_ids
        return {"allocations": [row(payload, c, min(i, 6), 1) for i, c in enumerate(payload["candidates"])]}

    mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert {item.study_target_id for item in planned} == target_ids
    assert sum(item.planned_minutes for item in planned) == 40


@pytest.mark.parametrize("omit_optional", [False, True])
def test_detailed_optional_target_can_use_slot_from_mandatory_preflight(tmp_path, monkeypatch, omit_optional):
    db, required = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=True, unit_minutes=30, units=1)
    optional = StudyTargetRepository(db).create(StudyTarget(
        id=0, participant_id=PID, kind=StudyTargetKind.MATERIAL, title="長い教材",
        unit_type=UnitType.PAGE, next_position=1, estimated_minutes_per_unit=60,
        ranges=[StudyTargetRange(0, 1, 1)],
    ))
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(NOW.weekday(), 18 * 60, 19 * 60),
        AvailableTime((NOW.weekday() + 1) % 7, 18 * 60, 18 * 60 + 30),
    ])

    def decide(payload):
        assert set(payload["required_target_ids"]) == {required, optional}
        by_target = {c["target_id"]: c for c in payload["candidates"]}
        assert {r["study_target_id"] for r in payload["reference_allocations"]} == {required, optional}
        if omit_optional:
            return {"allocations": [row(payload, by_target[required], 0)]}
        return {"allocations": [row(payload, by_target[optional], 0), row(payload, by_target[required], 1)]}

    calls = mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert {item.study_target_id for item in planned} == {required, optional}
    assert [item.planned_minutes for item in planned] == [60, 30]
    assert len(calls) == (2 if omit_optional else 1)



@pytest.mark.parametrize("omit_one", [False, True])
def test_detailed_reference_can_flex_for_minimum_coverage_within_free_time(tmp_path, monkeypatch, omit_one):
    db, first = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, unit_minutes=60, units=1)
    target_ids = {first}
    for i in range(2):
        target_ids.add(StudyTargetRepository(db).create(StudyTarget(
            id=0, participant_id=PID, kind=StudyTargetKind.MATERIAL, title=f"教材{i}",
            unit_type=UnitType.PAGE, next_position=1, estimated_minutes_per_unit=60,
            ranges=[StudyTargetRange(0, 1, 1)],
        )))
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(NOW.weekday(), 18 * 60, 21 * 60 + 10),
    ])

    def decide(payload):
        assert set(payload["required_target_ids"]) == target_ids
        assert payload["study_target_minutes_by_day"][payload["days"][0]] == 120
        candidates = payload["candidates"][:2] if omit_one else payload["candidates"]
        return {"allocations": [row(payload, c, 0, break_before=5 if i else 0)
                                for i, c in enumerate(candidates)]}

    calls = mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    planned = items(db, plan)
    assert PlanRepository(db).uses_reference_allocation(participant_id=PID, plan_id=plan.id) is omit_one
    from pathlib import Path

    from streamlit.testing.v1 import AppTest

    from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: NOW)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages/02_plan.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = PID
    app.run()
    assert not app.exception
    assert any("AIの提案を検証できなかった" in info.value for info in app.info) is omit_one
    assert {item.study_target_id for item in planned} == target_ids
    assert sum(item.planned_minutes for item in planned) == 180
    assert planned[-1].end_at == NOW.replace(hour=21, minute=10)
    assert {entry["study_target_id"] for entry in calls[0]["reference_allocations"]} == target_ids
    assert len(calls) == (2 if omit_one else 1)
    with connect(db) as conn:
        history = [tuple(r) for r in conn.execute("SELECT status, error_type FROM ai_interactions ORDER BY id")]
    if omit_one:
        assert history == [("FAILED", "AI_OUTPUT_INVALID"), ("FAILED", "AI_OUTPUT_INVALID"),
                           ("SKIPPED", "VALIDATED_REFERENCE_FALLBACK")]
    else:
        assert history == [("SUCCEEDED", None)]


def test_detailed_short_theme_remainder_is_offered(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=2)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "短い課題"))
    GoalRepository(db).create(Goal(
        id=0, participant_id=PID, study_target_id=theme, goal_type=GoalType.TEST,
        title="残り課題", importance=Importance.MEDIUM,
        deadline_at=NOW + timedelta(days=14), target_minutes=5,
    ))

    def decide(payload):
        assert set(payload["required_target_ids"]) == {material, theme}
        work = next(c for c in payload["candidates"] if c["target_id"] == theme)
        assert work["amount"] == 3 and work["scheduled_minutes"] == 10
        return {"allocations": [row(payload, c, 0) for c in payload["candidates"]]}

    mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert {item.study_target_id for item in planned} == {material, theme}


def test_detailed_no_available_time_cannot_save_empty_plan(tmp_path, monkeypatch):
    from services.plan_generation_pipeline_service import SchedulingFailedError

    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False)
    AvailabilityRepository(db).replace_available_times(PID, [])
    calls = mock_sdk(monkeypatch, lambda p: pytest.fail("no available time"))
    with pytest.raises(SchedulingFailedError, match="学習時間を確保できません"):
        generate(db)
    assert not calls
    assert not PlanRepository(db).list_by_participant(PID)


def test_limited_capacity_cannot_save_a_partial_plan(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=True, unit_minutes=60, units=1)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "数学予習"))
    AvailabilityRepository(db).replace_available_times(PID, [AvailableTime(1, 18*60, 19*60)])
    def decide(payload):
        assert set(payload["required_target_ids"]) == {material, theme}
        return {"allocations": [row(payload, c, 0) for c in payload["candidates"] if c["required"]]}
    calls = mock_sdk(monkeypatch, decide)
    with pytest.raises(AITargetCoverageError) as exc:
        generate(db)
    assert exc.value.missing_target_ids == (theme,)
    assert len(calls) == 2
    assert not PlanRepository(db).list_by_participant(PID)


def test_repeated_target_omission_recovers_using_validated_reference(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=2, unit_minutes=15)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "数学予習"))
    mock_sdk(monkeypatch, lambda payload: {"allocations": mock_workload_allocations(payload)})
    original = generate(db).plan
    calls = mock_sdk(monkeypatch, lambda payload: {
        "allocations": mock_workload_allocations(payload, only_targets={theme})
    })
    replacement = generate(db).plan
    assert len(calls) == 2
    status = PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW)
    assert status.active_plan == replacement
    assert replacement.version_no == original.version_no + 1
    assert {item.study_target_id for item in items(db, replacement)} == {material, theme}

    with connect(db) as conn:
        assert [tuple(r) for r in conn.execute("SELECT status, error_type FROM ai_interactions ORDER BY id DESC LIMIT 3")] == [("SKIPPED", "VALIDATED_REFERENCE_FALLBACK"), ("FAILED", "AI_OUTPUT_INVALID"), ("FAILED", "AI_OUTPUT_INVALID")]


def test_ai_selected_break_lengths_become_real_gaps_without_study_minutes(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=18)
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(NOW.weekday(), 18 * 60, 21 * 60)]
    )

    def decide(p):
        assert p["maximum_continuous_study_minutes"] == 60
        assert p["fixed_study_sessions"] == []
        return {"allocations": [
            row(p, c, 0, break_before=length)
            for c, length in zip(p["candidates"], (0, 10, 15))
        ]}

    calls = mock_sdk(monkeypatch, decide)
    result = generate(db)
    plan_items = items(db, result.plan)
    assert result.succeeded and len(calls) == 1
    assert [i.planned_minutes for i in plan_items] == [30, 30, 30]
    assert [int((b.start_at - a.end_at).total_seconds() // 60)
            for a, b in zip(plan_items, plan_items[1:])] == [10, 15]
    assert sum(i.planned_minutes for i in plan_items) == 90
    from ui.formatters import group_adjacent_plan_items
    assert len(group_adjacent_plan_items(plan_items)) == 3
    with connect(db) as connection:
        checkpoint = json.loads(connection.execute(
            "SELECT structured_output_json FROM ai_interactions WHERE status='SUCCEEDED'"
        ).fetchone()[0])
    assert [r["break_before_minutes"] for r in checkpoint["output"]["allocations"]] == [0, 10, 15]


def test_continuous_study_is_retried_and_recovers_with_reference(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=18)
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(NOW.weekday(), 18 * 60, 21 * 60)]
    )

    def corrected(p):
        pauses = (0, 0, 10) if p["correction"] else (0, 0, 0)
        return {"allocations": [row(p, c, 0, break_before=pause)
                                for c, pause in zip(p["candidates"], pauses)]}

    calls = mock_sdk(monkeypatch, corrected)
    previous = generate(db).plan
    assert len(calls) == 2
    assert "prolonged uninterrupted study" in calls[1]["correction"]
    calls = mock_sdk(monkeypatch, lambda p: {
        "allocations": [row(p, c, 0) for c in p["candidates"]]
    })
    replacement = generate(db).plan
    assert len(calls) == 2
    assert PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW).active_plan == replacement

    assert replacement.version_no == previous.version_no + 1
    planned = items(db, replacement)
    assert any(b.start_at - a.end_at >= timedelta(minutes=5) for a, b in zip(planned, planned[1:]))


def test_natural_gap_satisfies_requested_break_without_extra_delay(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=12)
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(NOW.weekday(), 18 * 60, 18 * 60 + 30),
        AvailableTime(NOW.weekday(), 18 * 60 + 50, 19 * 60 + 20),
    ])
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": [
        row(p, c, 0, break_before=10 if i else 0) for i, c in enumerate(p["candidates"])
    ]})
    plan = generate(db).plan
    first, second = items(db, plan)
    assert len(calls) == 1
    assert int((second.start_at - first.end_at).total_seconds() // 60) == 20
    assert to_jst(second.start_at) == NOW.replace(hour=18, minute=50)


def test_requested_break_that_does_not_fit_never_consumes_busy_time(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, units=12)
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(NOW.weekday(), 18 * 60, 19 * 60),
        AvailableTime((NOW.weekday() + 1) % 7, 18 * 60, 19 * 60),
    ])

    def decide(p):
        return {"allocations": [
            row(p, c, i if p["correction"] else 0, break_before=10 if i else 0)
            for i, c in enumerate(p["candidates"])
        ]}

    calls = mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    assert len(calls) == 2
    assert "plus break cannot fit" in calls[1]["correction"]
    assert [to_jst(item.start_at).date() for item in items(db, plan)] == [
        NOW.date(), NOW.date() + timedelta(days=1),
    ]


def test_required_work_shortage_after_allowing_recovery_is_reported_before_ai(tmp_path, monkeypatch):
    from services.plan_generation_pipeline_service import SchedulingFailedError

    db, target = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=18)
    with transaction(db) as connection:
        connection.execute("UPDATE study_targets SET deadline_date='2026-12-15' WHERE id=?", (target,))
    AvailabilityRepository(db).replace_available_times(PID, [
        AvailableTime(NOW.weekday(), 18 * 60, 19 * 60 + 30),
    ])
    calls = mock_sdk(monkeypatch, lambda _: pytest.fail("must check the constraint before AI"))
    service = PlanGenerationApplicationService(db_path=db)
    preview = service.preview(participant_id=PID, operation_type=PlanOperationType.INITIAL, now=NOW)
    assert preview.blocked and "休憩" in preview.messages[0]
    with pytest.raises(SchedulingFailedError, match="5分不足"):
        generate(db)
    assert not calls


@pytest.mark.parametrize("mode", [PlanningTimeMode.DAILY_TARGET, PlanningTimeMode.UNSPECIFIED])
def test_clockless_breaks_do_not_reduce_study_target_or_create_extra_plan_items(tmp_path, monkeypatch, mode):
    db, _ = setup(tmp_path, mode, deadline=False, units=18, target_minutes=90)
    def decide(p):
        c = p["candidates"][0]
        return {"allocations": [
            row(p, c, 0, amount=9),
            row(p, c, 0, amount=9, break_before=15 if p["correction"] else 0),
        ]}
    calls = mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    assert len(calls) == 2
    assert "Continuous study" in calls[1]["correction"]
    saved = items(db, plan)
    assert len(saved) == 2
    assert sum(i.planned_minutes for i in saved) == 90
    assert all(i.start_at is None and i.end_at is None for i in saved)


def test_fixed_study_between_generated_rows_counts_towards_recovery(tmp_path):
    from ai.day_planning_models import DayPlanningOutput
    from domain.enums import PlanItemOrigin
    from domain.models import PlanItem
    from planning.ai_day_allocation import detailed_candidates, place_detailed
    from planning.free_slot_builder import FreeSlot
    from planning.work_chunk_builder import WorkChunk

    db, target_id = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=12)
    target = StudyTargetRepository(db).get_by_id(PID, target_id)
    start = NOW.replace(hour=18)
    fixed = PlanItem(
        id=1, plan_id=1, study_target_id=target.id,
        start_at=start + timedelta(minutes=30), end_at=start + timedelta(minutes=60),
        origin=PlanItemOrigin.USER_MODIFIED, planned_minutes=30, range_start=7, range_end=8,
    )
    chunks = [
        WorkChunk(
            chunk_id=str(i), study_target_id=target.id, kind=StudyTargetKind.MATERIAL,
            estimated_minutes=30, scheduled_duration_minutes=30, sequence_no=i,
            mandatory=False, required_by_goal_ids=(), range_start=first, range_end=last,
        )
        for i, (first, last) in enumerate([(1, 6), (9, 12)], 1)
    ]
    candidates = detailed_candidates(chunks, [target], [])
    payload = {"days": [NOW.date().isoformat()]}
    output = DayPlanningOutput.model_validate({
        "allocations": [row(payload, c.payload(), 0, break_before=10 if i else 0)
                        for i, c in enumerate(candidates)]
    })
    slots = [FreeSlot(start, start + timedelta(minutes=30)),
             FreeSlot(start + timedelta(minutes=60), start + timedelta(minutes=120))]
    result = place_detailed(output, candidates, [NOW.date()], [target], slots, {}, fixed_items=[fixed])
    assert result[0].start_at == start
    assert result[1].start_at == fixed.end_at + timedelta(minutes=10)


def test_single_long_indivisible_material_unit_is_not_split_or_joined_to_other_work(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, unit_minutes=75, units=2)
    AvailabilityRepository(db).replace_available_times(PID, [AvailableTime(NOW.weekday(), 18 * 60, 21 * 60)])
    def decide(p):
        return {"allocations": [
            row(p, c, 0, break_before=15 if i and p["correction"] else 0)
            for i, c in enumerate(p["candidates"])
        ]}
    calls = mock_sdk(monkeypatch, decide)
    first, second = items(db, generate(db).plan)
    assert len(calls) == 2
    assert first.range_start == first.range_end == 1
    assert second.range_start == second.range_end == 2
    assert first.planned_minutes == second.planned_minutes == 75
    assert second.start_at - first.end_at == timedelta(minutes=15)


def test_earlier_break_does_not_shorten_unused_slots_after_fixed_session(tmp_path):
    from ai.day_planning_models import DayPlanningOutput
    from domain.enums import PlanItemOrigin
    from domain.models import PlanItem
    from planning.ai_day_allocation import detailed_candidates, place_detailed
    from planning.free_slot_builder import FreeSlot
    from planning.work_chunk_builder import WorkChunk

    db, target_id = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=18)
    target = StudyTargetRepository(db).get_by_id(PID, target_id)
    start = NOW.replace(hour=9)
    fixed = PlanItem(
        id=1, plan_id=1, study_target_id=target.id,
        start_at=start + timedelta(minutes=90), end_at=start + timedelta(minutes=120),
        origin=PlanItemOrigin.USER_MODIFIED, planned_minutes=30, range_start=13, range_end=14,
    )
    chunks = [
        WorkChunk(
            chunk_id=str(i), study_target_id=target.id, kind=StudyTargetKind.MATERIAL,
            estimated_minutes=30, scheduled_duration_minutes=30, sequence_no=i,
            mandatory=False, required_by_goal_ids=(), range_start=first, range_end=last,
        )
        for i, (first, last) in enumerate([(1, 6), (7, 12), (15, 18)], 1)
    ]
    candidates = detailed_candidates(chunks, [target], [])
    payload = {"days": [NOW.date().isoformat()]}
    output = DayPlanningOutput.model_validate({
        "allocations": [row(payload, c.payload(), 0, break_before=pause)
                        for c, pause in zip(candidates, (0, 20, 5))]
    })
    slots = [FreeSlot(start, fixed.start_at), FreeSlot(fixed.end_at, fixed.end_at + timedelta(minutes=60))]
    result = place_detailed(output, candidates, [NOW.date()], [target], slots, {}, fixed_items=[fixed])
    assert result[0].start_at == start
    assert result[1].start_at == start + timedelta(minutes=50)
    assert result[2].start_at == fixed.end_at + timedelta(minutes=5)


def test_target_coverage_cannot_ignore_required_recovery(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, unit_minutes=60, units=1)
    second = StudyTargetRepository(db).create(StudyTarget(
        id=0, participant_id=PID, kind=StudyTargetKind.MATERIAL, title="別の教材",
        unit_type=UnitType.PAGE, next_position=1, estimated_minutes_per_unit=60,
        ranges=[StudyTargetRange(0, 1, 1)],
    ))
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(NOW.weekday(), 18 * 60, 20 * 60)]
    )
    def decide(p):
        # Two 60-minute units cannot both fit here with a recovery gap.
        assert set(p["required_target_ids"]) == {material, second}
        c = next(c for c in p["candidates"] if c["target_id"] == material)
        return {"allocations": [row(p, c, 0)]}
    calls = mock_sdk(monkeypatch, decide)
    with pytest.raises(AITargetCoverageError):
        generate(db)
    assert len(calls) == 2
    assert not PlanRepository(db).list_by_participant(PID)


def test_missing_break_field_is_retried_instead_of_silently_assuming_zero(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=6)
    def decide(p):
        value = row(p, p["candidates"][0], 0)
        if not p["correction"]:
            value.pop("break_before_minutes")
        return {"allocations": [value]}
    calls = mock_sdk(monkeypatch, decide)
    assert generate(db).succeeded
    assert len(calls) == 2


def test_breaks_survive_saved_allocation_checkpoint_resume(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=12)
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": [
        row(p, c, 0, break_before=15 if i else 0) for i, c in enumerate(p["candidates"])
    ]})
    original = PlanRepository.save_generated_plan_atomic

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted()

    monkeypatch.setattr(PlanRepository, "save_generated_plan_atomic", interrupt)
    with pytest.raises(Interrupted):
        generate(db)
    service = PlanGenerationApplicationService(db_path=db)
    attempt = service.get_active_attempt(participant_id=PID)
    monkeypatch.setattr(PlanRepository, "save_generated_plan_atomic", original)
    plan = service.resume_scheduling(participant_id=PID, attempt_id=attempt.id, now=NOW).plan
    first, second = items(db, plan)
    assert second.start_at - first.end_at == timedelta(minutes=15)
    assert len(calls) == 1


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_study_volume_retries_short_plan_and_fills_attainable_days(tmp_path, monkeypatch, mode):
    from collections import Counter

    db, material = setup(tmp_path, mode, deadline=False, units=12, target_minutes=90)
    if mode == PlanningTimeMode.DAILY_TARGET:
        ParticipantRepository(db).save_time_settings(
            participant_id=PID, mode=mode, daily_target_minutes=90, weekend_target_minutes=150,
        )
    theme = StudyTargetRepository(db).create(
        StudyTarget(0, PID, StudyTargetKind.THEME, "数学予習")
    )
    if mode == PlanningTimeMode.DETAILED:
        AvailabilityRepository(db).replace_available_times(
            PID, [AvailableTime(i, 13 * 60, 18 * 60) for i in range(7)]
        )

    def sparse(payload):
        c = next(c for c in payload["candidates"] if c["target_id"] == material)
        practice = next(c for c in payload["candidates"] if c["target_id"] == theme)
        return {"allocations": [row(payload, c, 0), row(payload, practice, 1, 10)]}

    def decide(payload):
        expected = {
            day: (150 if datetime.fromisoformat(day).weekday() >= 5 else 90) if mode == PlanningTimeMode.DAILY_TARGET
            else 240 if datetime.fromisoformat(day).weekday() >= 5 else 120
            for day in payload["days"]
        }
        assert payload["study_target_minutes_by_day"] == expected
        assert payload["minimum_study_minutes_by_day"] == expected
        assert payload["minimum_total_study_minutes"] == sum(expected.values())
        if not payload["correction"]:
            return sparse(payload)
        assert "Study volume is too low" in payload["correction"]
        return {"allocations": mock_workload_allocations(payload)}

    calls = mock_sdk(monkeypatch, decide)
    original = generate(db).plan
    if mode == PlanningTimeMode.DAILY_TARGET:
        assert original.daily_target_minutes == 90
        assert original.weekend_target_minutes == 150
        assert PlanRepository(db).list_by_participant(PID) == [original]
    assert len(calls) == 2
    planned = items(db, original)
    totals = Counter()
    for item in planned:
        day = item.study_date or to_jst(item.start_at).date()
        totals[day.isoformat()] += item.planned_minutes
    assert totals == calls[0]["study_target_minutes_by_day"]
    assert {item.study_target_id for item in planned} == {material, theme}

    # A repeated sparse response is recovered within the same generation.
    calls = mock_sdk(monkeypatch, sparse)
    replacement = generate(db).plan
    assert len(calls) == 2
    assert PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW).active_plan == replacement
    assert replacement.version_no == original.version_no + 1
    assert sum(i.planned_minutes for i in items(db, replacement)) == sum(totals.values())


@pytest.mark.parametrize("mode", [PlanningTimeMode.DAILY_TARGET, PlanningTimeMode.UNSPECIFIED])
def test_finite_registered_work_does_not_get_padded_to_daily_reference(tmp_path, monkeypatch, mode):
    db, _ = setup(tmp_path, mode, deadline=False, units=4, target_minutes=90)
    def decide(payload):
        assert payload["minimum_total_study_minutes"] == 20
        assert payload["minimum_study_minutes_by_day"] == {}
        return {"allocations": mock_workload_allocations(payload)}
    calls = mock_sdk(monkeypatch, decide)
    assert sum(item.planned_minutes for item in items(db, generate(db).plan)) == 20
    assert len(calls) == 1


def test_daily_replan_credits_study_already_recorded_today(tmp_path, monkeypatch):
    from domain.enums import StudyResultStatus
    from services.study_result_service import StudyResultService

    db, _ = setup(tmp_path, PlanningTimeMode.DAILY_TARGET, deadline=False, units=60, target_minutes=60)
    mock_sdk(monkeypatch, lambda p: {"allocations": mock_workload_allocations(p)})
    initial = generate(db).plan
    first = items(db, initial)[0]
    assert first.planned_minutes == 60
    StudyResultService(db_path=db).record(
        participant_id=PID, plan_item_id=first.id,
        status=StudyResultStatus.COMPLETED, actual_end_position=first.range_end, now=NOW,
    )
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": mock_workload_allocations(p)})
    plan = generate(db).plan
    assert calls[0]["study_target_minutes_by_day"][NOW.date().isoformat()] == 0
    assert all(item.study_date > NOW.date() for item in items(db, plan))
    assert all(item.range_start > first.range_end for item in items(db, plan))


def test_tight_calendar_allows_ai_to_use_longer_recovery_than_feasibility_gap(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=1, unit_minutes=60)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    AvailabilityRepository(db).replace_available_times(
        PID, [AvailableTime(NOW.weekday(), 18 * 60, 20 * 60)]
    )

    def decide(payload):
        day = payload["days"][0]
        assert payload["study_target_minutes_by_day"][day] == 115
        assert payload["minimum_study_minutes_by_day"][day] == 110
        material_candidate = next(c for c in payload["candidates"] if c["target_id"] == material)
        a, b, *_ = [c for c in payload["candidates"] if c["target_id"] == theme]
        return {"allocations": [
            row(payload, material_candidate, 0),
            row(payload, a, 0, break_before=10),
            row(payload, b, 0, amount=20),
        ]}

    calls = mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert len(calls) == 1
    assert sum(item.planned_minutes for item in planned) == 110
    assert planned[1].start_at - planned[0].end_at == timedelta(minutes=10)


def test_required_deadline_overload_does_not_allow_skipping_later_study_days(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DAILY_TARGET, deadline=False, units=6, unit_minutes=15)
    with transaction(db) as connection:
        connection.execute("UPDATE study_targets SET deadline_date='2026-12-15' WHERE id=?", (material,))
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))

    def decide(payload):
        required = next(c for c in payload["candidates"] if c["required"])
        allocations = [
            row(payload, required, 0, amount=4),
            row(payload, required, 0, amount=2, break_before=10),
        ]
        practice = next(c for c in payload["candidates"] if c["target_id"] == theme)
        if payload["correction"]:
            assert "Study volume is too low" in payload["correction"]
            allocations.extend(row(payload, practice, i, amount=60) for i in range(1, 7))
        else:
            allocations.append(row(payload, practice, 1, amount=1))
        return {"allocations": allocations}

    calls = mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    assert len(calls) == 2
    assert sum(item.planned_minutes for item in items(db, plan)) == 450


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
@pytest.mark.parametrize("legacy_goal", [False, True])
def test_future_deadline_plans_only_paced_weekly_work_and_all_targets(tmp_path, monkeypatch, mode, legacy_goal):
    db, math_id = setup(tmp_path, mode, deadline=False, units=50, unit_minutes=10, target_minutes=60)
    if mode == PlanningTimeMode.DAILY_TARGET:
        ParticipantRepository(db).save_time_settings(
            participant_id=PID, mode=mode, daily_target_minutes=60, weekend_target_minutes=120,
        )
    if legacy_goal:
        GoalRepository(db).create(Goal(
            id=0, participant_id=PID, study_target_id=math_id, goal_type=GoalType.ASSIGNMENT,
            title="数学ワーク", importance=Importance.HIGH,
            deadline_at=datetime(2027, 1, 8, tzinfo=JST), deadline_is_date_only=True,
            ranges=[GoalRange(1, 50)],
        ))
    else:
        with transaction(db) as connection:
            connection.execute("UPDATE study_targets SET deadline_date='2027-01-07' WHERE id=?", (math_id,))
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    other = StudyTargetRepository(db).create(StudyTarget(
        id=0, participant_id=PID, kind=StudyTargetKind.MATERIAL, title="理科ワーク",
        unit_type=UnitType.PAGE, estimated_minutes_per_unit=5, next_position=1,
        ranges=[StudyTargetRange(0, 1, 4)],
    ))
    now = datetime(2026, 12, 19, 10, tzinfo=JST)

    def decide(payload):
        pace, = payload["weekly_progress"]
        assert pace["deadline"] == "2027-01-07"
        assert pace["remaining_amount_through_deadline"] == 50
        if mode == PlanningTimeMode.DAILY_TARGET:
            assert pace["available_study_minutes_this_week"] == 540
            assert pace["available_study_minutes_after_this_week_until_deadline"] == 1020
        assert pace["recommended_amount_this_week"] == 18
        candidates = [c for c in payload["candidates"] if c["target_id"] == math_id]
        assert sum(c["amount"] for c in candidates) == 18
        assert not any(c["required"] for c in candidates)
        assert payload["minimum_weekly_amount_by_target"][str(math_id)] == 18
        assert {r["study_target_id"] for r in payload["reference_allocations"]} == {math_id, theme, other}
        return {"allocations": payload["reference_allocations"]}

    calls = mock_sdk(monkeypatch, decide)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=now,
    ).plan
    planned = items(db, plan)
    math_items = [i for i in planned if i.study_target_id == math_id]
    assert len(calls) == 1
    assert {i.study_target_id for i in planned} == {math_id, theme, other}
    assert sum(i.range_end - i.range_start + 1 for i in math_items) == 18
    assert math_items[0].range_start == 1 and math_items[-1].range_end == 18
    assert len({i.study_date or to_jst(i.start_at).date() for i in math_items}) >= 2


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_future_deadline_overallocation_recovers_in_one_generation(tmp_path, monkeypatch, mode):
    db, math_id = setup(tmp_path, mode, deadline=False, units=50, unit_minutes=5)
    with transaction(db) as connection:
        connection.execute("UPDATE study_targets SET deadline_date='2027-01-07' WHERE id=?", (math_id,))
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))

    def decide(payload):
        allocations = payload["reference_allocations"]
        assert allocations
        first_math = next(r for r in allocations if r["study_target_id"] == math_id)
        first_math["amount"] = 50
        return {"allocations": allocations}

    calls = mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    assert len(calls) == 2
    planned = items(db, plan)
    assert {i.study_target_id for i in planned} == {math_id, theme}
    assert sum(i.range_end - i.range_start + 1 for i in planned if i.study_target_id == math_id) == calls[0]["weekly_progress"][0]["recommended_amount_this_week"]
    with connect(db) as connection:
        assert connection.execute("SELECT error_type FROM ai_interactions ORDER BY id DESC LIMIT 1").fetchone()[0] == "VALIDATED_REFERENCE_FALLBACK"


def test_pace_uses_confirmed_remaining_range_and_future_busy_days(tmp_path, monkeypatch):
    from domain.models import BusyEvent

    db, math_id = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=50, unit_minutes=10)
    with transaction(db) as connection:
        connection.execute("UPDATE study_targets SET next_position=21, deadline_date='2027-01-07' WHERE id=?", (math_id,))
    AvailabilityRepository(db).add_busy_event(PID, BusyEvent(
        datetime(2026, 12, 22, tzinfo=JST), datetime(2027, 1, 2, tzinfo=JST),
    ))

    def decide(payload):
        pace, = payload["weekly_progress"]
        assert pace["remaining_amount_through_deadline"] == 30
        assert pace["recommended_amount_this_week"] == 17  # 7 of 13 usable dates
        return {"allocations": payload["reference_allocations"]}

    calls = mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert len(calls) == 1
    assert planned[0].range_start == 21 and planned[-1].range_end == 37


def test_tiny_daily_target_recovers_repeated_omission_with_minimum_overload(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DAILY_TARGET, deadline=False,
                         units=3, unit_minutes=20, target_minutes=5)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))

    def decide(payload):
        assert {r["study_target_id"] for r in payload["reference_allocations"]} == {material, theme}
        practice = next(c for c in payload["candidates"] if c["target_id"] == theme)
        return {"allocations": [row(payload, practice, i, 5) for i in range(7)]}

    calls = mock_sdk(monkeypatch, decide)
    planned = items(db, generate(db).plan)
    assert len(calls) == 2
    assert {i.study_target_id for i in planned} == {material, theme}
    assert sum(i.planned_minutes for i in planned if i.study_target_id == material) == 20
    with connect(db) as connection:
        assert connection.execute("SELECT error_type FROM ai_interactions ORDER BY id DESC LIMIT 1").fetchone()[0] == "VALIDATED_REFERENCE_FALLBACK"


def test_image_like_four_targets_recover_two_missing_themes(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, unit_minutes=14.6, units=57)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET title='数学リベンジャーズ', next_position=9, deadline_date='2027-01-07' WHERE id=?", (material,))
    math_id, english_id, reader_id = [StudyTargetRepository(db).create(StudyTarget(
        0, PID, StudyTargetKind.THEME, title,
    )) for title in ("数学予習", "英語予習", "サイドリーダー")]
    windows = [AvailableTime(day, start, end) for day in range(7)
               for start, end in ([(450, 500), (1125, 1170), (1260, 1380)] if day < 5
                                  else [(510, 720), (780, 1140), (1245, 1340)])]
    AvailabilityRepository(db).replace_available_times(PID, windows)
    all_ids = {material, math_id, english_id, reader_id}
    def decide(payload):
        assert set(payload["required_target_ids"]) == all_ids
        assert {c["target_id"] for c in payload["candidates"]} == all_ids
        assert {r["study_target_id"] for r in payload["reference_allocations"]} == all_ids
        return {"allocations": [r for r in payload["reference_allocations"]
                                if r["study_target_id"] in {material, reader_id}]}
    calls = mock_sdk(monkeypatch, decide)
    now = datetime(2026, 12, 19, 13, 33, tzinfo=JST)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=now,
    ).plan
    planned = items(db, plan)
    assert {i.study_target_id for i in planned} == all_ids
    assert plan.version_no == 1 and len(calls) == 2
    material_items = [i for i in planned if i.study_target_id == material]
    assert material_items[0].range_start == 9 and material_items[-1].range_end < 57
    with connect(db) as conn:
        assert [tuple(r) for r in conn.execute("SELECT status, error_type FROM ai_interactions ORDER BY id")] == [
            ("FAILED", "AI_OUTPUT_INVALID"), ("FAILED", "AI_OUTPUT_INVALID"),
            ("SKIPPED", "VALIDATED_REFERENCE_FALLBACK"),
        ]


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_missing_candidate_is_detected_independently_of_weekly_limit(tmp_path, monkeypatch, mode):
    db, material = setup(tmp_path, mode, deadline=False, units=2)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    mock_sdk(monkeypatch, lambda p: {"allocations": mock_workload_allocations(p)})
    original = generate(db).plan
    from planning.weekly_progress import limit_weekly_candidates
    def drop_target(*args, **kwargs):
        return [c for c in limit_weekly_candidates(*args, **kwargs) if c.target_id != theme]
    monkeypatch.setattr("services.plan_generation_pipeline_service.limit_weekly_candidates", drop_target)
    calls = mock_sdk(monkeypatch, lambda p: pytest.fail("missing candidate must be detected before AI"))
    with pytest.raises(AITargetCoverageError) as exc:
        generate(db)
    assert exc.value.missing_target_ids == (theme,)
    assert not calls
    assert {i.study_target_id for i in items(db, original)} == {material, theme}
    assert PlanRepository(db).list_by_participant(PID) == [original]


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_atomic_save_checks_actual_rows_even_after_valid_ai_output(tmp_path, monkeypatch, mode):
    db, _ = setup(tmp_path, mode, deadline=False, units=2)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": p["reference_allocations"]})
    method = "save_generated_plan_atomic" if mode == PlanningTimeMode.DETAILED else "save_generated_daily_plan_atomic"
    original = getattr(PlanRepository, method)
    def drop_before_insert(self, **kwargs):
        if mode == PlanningTimeMode.DETAILED:
            kwargs["scheduled_chunks"] = tuple(p for p in kwargs["scheduled_chunks"] if p.chunk.study_target_id != theme)
        else:
            kwargs["tasks"] = tuple(t for t in kwargs["tasks"] if t.study_target_id != theme)
        return original(self, **kwargs)
    monkeypatch.setattr(PlanRepository, method, drop_before_insert)
    with pytest.raises(AITargetCoverageError) as exc:
        generate(db)
    assert exc.value.missing_target_ids == (theme,)
    assert len(calls) == 1
    with connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM plan_items").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM plan_generation_attempts").fetchone()[0] == "FAILED"


def test_preflight_names_optional_target_that_cannot_fit_a_contiguous_window(tmp_path, monkeypatch):
    db, _ = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, unit_minutes=60, units=1)
    AvailabilityRepository(db).replace_available_times(PID, [AvailableTime(NOW.weekday(), 18 * 60, 18 * 60 + 30)])
    report = PlanGenerationApplicationService(db_path=db).preview(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=NOW,
    )
    assert report.blocked
    assert "英単語" in report.messages[0] and "60分" in report.messages[0] and "連続した空き枠は30分" in report.messages[0]
    mock_sdk(monkeypatch, lambda p: pytest.fail("must not call AI"))
    from services.plan_generation_pipeline_service import SchedulingFailedError
    with pytest.raises(SchedulingFailedError, match="連続した空き枠は30分"):
        generate(db)


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
@pytest.mark.parametrize("tamper", [False, True])
def test_reference_fallback_checkpoint_revalidates_all_targets_on_resume(tmp_path, monkeypatch, mode, tamper):
    db, material = setup(tmp_path, mode, deadline=False, units=2, unit_minutes=15)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": [r for r in p["reference_allocations"]
                                                           if r["study_target_id"] == material]})
    method = "save_generated_plan_atomic" if mode == PlanningTimeMode.DETAILED else "save_generated_daily_plan_atomic"
    original = getattr(PlanRepository, method)
    class Interrupted(BaseException):
        pass
    def interrupt(*args, **kwargs):
        raise Interrupted()
    monkeypatch.setattr(PlanRepository, method, interrupt)
    with pytest.raises(Interrupted):
        generate(db)
    service = PlanGenerationApplicationService(db_path=db)
    attempt = service.get_active_attempt(participant_id=PID)
    assert attempt.stage.value == "SCHEDULING" and len(calls) == 2
    monkeypatch.setattr(PlanRepository, method, original)
    if tamper:
        with transaction(db) as conn:
            record = conn.execute("SELECT id, structured_output_json FROM ai_interactions WHERE error_type='VALIDATED_REFERENCE_FALLBACK'").fetchone()
            value = json.loads(record["structured_output_json"])
            value["output"]["allocations"] = [r for r in value["output"]["allocations"] if r["study_target_id"] != theme]
            conn.execute("UPDATE ai_interactions SET structured_output_json=? WHERE id=?", (json.dumps(value), record["id"]))
        with pytest.raises(AITargetCoverageError):
            service.resume_scheduling(participant_id=PID, attempt_id=attempt.id, now=NOW)
        assert not PlanRepository(db).list_by_participant(PID)
    else:
        result = service.resume_scheduling(participant_id=PID, attempt_id=attempt.id, now=NOW)
        assert {i.study_target_id for i in items(db, result.plan)} == {material, theme}
        assert PlanRepository(db).uses_reference_allocation(participant_id=PID, plan_id=result.plan.id)
    assert len(calls) == 2


def test_completed_quantified_theme_is_not_reintroduced_by_minimum_policy(tmp_path, monkeypatch):
    from domain.enums import StudyResultStatus
    from domain.models import LearningPolicy
    from repositories.learning_policy_repository import LearningPolicyRepository
    from services.study_result_service import StudyResultService

    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=2)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "完了する課題"))
    GoalRepository(db).create(Goal(
        id=0, participant_id=PID, study_target_id=theme, goal_type=GoalType.TEST, title="課題",
        importance=Importance.MEDIUM, deadline_at=NOW + timedelta(days=4), target_minutes=10,
    ))
    mock_sdk(monkeypatch, lambda p: {"allocations": p["reference_allocations"]})
    original = generate(db).plan
    theme_item = next(i for i in items(db, original) if i.study_target_id == theme)
    StudyResultService(db_path=db).record(participant_id=PID, plan_item_id=theme_item.id,
                                         status=StudyResultStatus.COMPLETED, actual_minutes=10, now=theme_item.end_at)
    LearningPolicyRepository(db).create(PID, LearningPolicy(
        theme, "継続学習", Importance.MEDIUM, minimum_sessions_per_week=1, minimum_minutes=10,
    ))
    def decide(payload):
        assert set(payload["required_target_ids"]) == {material}
        assert {c["target_id"] for c in payload["candidates"]} == {material}
        return {"allocations": payload["reference_allocations"]}
    calls = mock_sdk(monkeypatch, decide)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.INITIAL, now=theme_item.end_at,
    ).plan
    assert len(calls) == 1
    assert {i.study_target_id for i in items(db, plan)} == {material}
    assert any(i.study_target_id == theme for i in items(db, original))


def test_long_deadline_and_fixed_item_coverage_survive_replan(tmp_path, monkeypatch):
    db, material = setup(tmp_path, PlanningTimeMode.DETAILED, deadline=False, units=50, unit_minutes=10)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET deadline_date='2027-01-07' WHERE id=?", (material,))
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英語予習"))
    mock_sdk(monkeypatch, lambda p: {"allocations": p["reference_allocations"]})
    original = generate(db).plan
    fixed = next(i for i in items(db, original) if i.study_target_id == material)
    with transaction(db) as conn:
        conn.execute("UPDATE plan_items SET origin='USER_MODIFIED' WHERE id=?", (fixed.id,))
    def decide(payload):
        assert payload["already_scheduled_target_ids"] == [material]
        assert payload["required_target_ids"] == [theme]
        assert payload["weekly_progress"]
        assert {r["study_target_id"] for r in payload["reference_allocations"]} >= {theme}
        return {"allocations": [r for r in payload["reference_allocations"] if r["study_target_id"] == material]}
    calls = mock_sdk(monkeypatch, decide)
    plan = PlanGenerationApplicationService(db_path=db).generate(
        participant_id=PID, operation_type=PlanOperationType.REPLAN_NOW, now=NOW + timedelta(minutes=5),
    ).plan
    planned = items(db, plan)
    carried = next(i for i in planned if i.carried_from_plan_item_id == fixed.id)
    assert (carried.start_at, carried.end_at, carried.range_start, carried.range_end) == (fixed.start_at, fixed.end_at, fixed.range_start, fixed.range_end)
    assert {i.study_target_id for i in planned} == {material, theme}
    assert sum(i.range_end - i.range_start + 1 for i in planned if i.study_target_id == material) < 50
    assert len(calls) == 2


def _theme_only_database(tmp_path, mode, *, daily_target=30, deadline_date=None, continuation=False):
    from domain.models import LearningPolicy
    from services.study_target_settings_service import StudyTargetSettingsService

    db, material = setup(tmp_path, mode, deadline=False, units=1, target_minutes=daily_target)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET next_position=2 WHERE id=?", (material,))
    target = StudyTarget(
        0, PID, StudyTargetKind.THEME, "英語予習", deadline_date=deadline_date,
        continue_after_time_goal=continuation,
    )
    theme = StudyTargetSettingsService(db).create_with_policy(
        target=target, policy=LearningPolicy.default_for_target(target),
        expected_version=ParticipantRepository(db).get_planning_data_version(PID),
    )
    return db, theme


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
@pytest.mark.parametrize("operation", [PlanOperationType.REPLAN_NOW, PlanOperationType.REPLAN_TOMORROW])
@pytest.mark.parametrize("actual_minutes", [None, 30])
@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("continuation", [False, True])
def test_recurring_theme_remains_after_record_and_later_week(tmp_path, monkeypatch, mode, operation, actual_minutes, dated, continuation):
    from domain.enums import StudyResultStatus
    from repositories.study_result_repository import StudyResultRepository
    from services.study_result_service import StudyResultService

    db, theme = _theme_only_database(tmp_path, mode, deadline_date=NOW.date()+timedelta(days=3) if dated else None, continuation=continuation)
    assert StudyTargetRepository(db).get_by_id(PID, theme).continue_after_time_goal is continuation
    service = PlanGenerationApplicationService(db_path=db)
    def decide(payload):
        assert set(payload["required_target_ids"]) == {theme}
        assert {candidate["target_id"] for candidate in payload["candidates"]} == {theme}
        return {"allocations": payload["reference_allocations"]}
    calls = mock_sdk(monkeypatch, decide)
    initial = generate(db).plan
    item = items(db, initial)[0]
    recorded_at = item.end_at or NOW + timedelta(minutes=30)
    result = StudyResultService(db_path=db).record(participant_id=PID, plan_item_id=item.id,
        status=StudyResultStatus.COMPLETED, actual_minutes=actual_minutes, now=recorded_at)
    updated = service.generate(participant_id=PID, operation_type=operation, now=recorded_at).plan
    assert {i.study_target_id for i in items(db, updated)} == {theme}
    assert updated.version_no == initial.version_no + 1
    if mode == PlanningTimeMode.DAILY_TARGET and not dated:
        if operation == PlanOperationType.REPLAN_NOW:
            day = recorded_at.date().isoformat()
            assert calls[-1]["study_target_minutes_by_day"][day] == 0
            assert all(i.study_date > recorded_at.date() for i in items(db, updated))
        else:
            assert calls[-1]["study_target_minutes_by_day"][calls[-1]["days"][0]] == 30
    next_week = service.generate(participant_id=PID, operation_type=operation,
                                 now=recorded_at + timedelta(days=8)).plan
    assert {i.study_target_id for i in items(db, next_week)} == {theme}
    assert StudyResultRepository(db).get_by_plan_item(participant_id=PID, plan_item_id=item.id) == result
    assert len(StudyResultRepository(db).list_plan_results(participant_id=PID, plan_id=initial.id)) == 1
    assert not StudyResultRepository(db).list_plan_results(participant_id=PID, plan_id=updated.id)
    assert StudyTargetRepository(db).get_by_id(PID, theme).archived_at is None
    assert len(calls) == 3


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
@pytest.mark.parametrize("operation", [PlanOperationType.REPLAN_NOW, PlanOperationType.REPLAN_TOMORROW])
@pytest.mark.parametrize("continue_after", [False, True])
def test_finite_theme_residual_and_explicit_continuation_with_correction(tmp_path, monkeypatch, mode, operation, continue_after):
    from domain.enums import StudyResultStatus
    from domain.models import LearningPolicy
    from repositories.participant_repository import ParticipantRepository
    from repositories.study_result_repository import StudyResultRepository
    from services.study_result_service import StudyResultService
    from services.study_target_settings_service import StudyTargetSettingsService

    db, theme = _theme_only_database(tmp_path, mode, daily_target=60)
    target_repo = StudyTargetRepository(db)
    goal_id = GoalRepository(db).create(Goal(0, PID, theme, GoalType.TEST, "30分の目標",
                                             NOW + timedelta(days=3), Importance.MEDIUM, target_minutes=30))
    result_repo = StudyResultRepository(db)
    generator = PlanGenerationApplicationService(db_path=db)
    results = StudyResultService(db_path=db)
    calls = mock_sdk(monkeypatch, lambda payload: {"allocations": payload["reference_allocations"]})
    initial = generate(db).plan
    assert sum(c["amount"] for c in calls[-1]["candidates"]) == 30
    item = items(db, initial)[0]
    recorded_at = item.end_at or NOW + timedelta(minutes=30)
    original = results.record(participant_id=PID, plan_item_id=item.id, status=StudyResultStatus.COMPLETED,
                              actual_minutes=10, now=recorded_at)
    assert target_repo.get_by_id(PID, theme).continue_after_time_goal is False
    if continue_after:
        target = target_repo.get_by_id(PID, theme)
        version = ParticipantRepository(db).get_planning_data_version(PID)
        StudyTargetSettingsService(db).update_settings(
            participant_id=PID, study_target_id=theme, title=target.title, note=target.note,
            deadline_date=target.deadline_date, estimated_minutes_per_unit=None,
            policy=LearningPolicy.default_for_target(target), expected_version=version,
            continue_after_time_goal=True,
        )
        assert ParticipantRepository(db).get_planning_data_version(PID) == version + 1
        assert result_repo.get_by_plan_item(participant_id=PID, plan_item_id=item.id) == original
    def replan():
        return generator.generate(participant_id=PID, operation_type=operation, now=recorded_at).plan
    first = replan()
    assert sum(c["amount"] for c in calls[-1]["candidates"]) == 20
    assert not any(c.get("recurring") for c in calls[-1]["candidates"])
    assert all(i.study_target_id == theme for i in items(db, first))
    results.correct(participant_id=PID, plan_item_id=item.id, status=StudyResultStatus.PARTIAL,
                    actual_minutes=30, now=recorded_at)
    count = len(calls)
    attained = replan()
    assert result_repo.sum_theme_actual_minutes_by_target(participant_id=PID)[theme] == 30
    if continue_after:
        assert len(calls) == count + 1
        assert {i.study_target_id for i in items(db, attained)} == {theme}
        assert all(c.get("recurring") for c in calls[-1]["candidates"])
        assert not results.theme_requires_actual_minutes(participant_id=PID, study_target_id=theme)
    else:
        assert len(calls) == count
        assert not items(db, attained)
        with connect(db) as conn:
            row = conn.execute("SELECT status,error_type FROM ai_interactions ORDER BY id DESC LIMIT 1").fetchone()
        assert tuple(row) == ("SKIPPED", "NO_ALLOCATABLE_WORK")
    results.correct(participant_id=PID, plan_item_id=item.id, status=StudyResultStatus.PARTIAL,
                    actual_minutes=25, now=recorded_at)
    residual = replan()
    assert sum(c["amount"] for c in calls[-1]["candidates"]) == 5
    assert not any(c.get("recurring") for c in calls[-1]["candidates"])
    assert {i.study_target_id for i in items(db, residual)} == {theme}
    assert result_repo.sum_theme_actual_minutes_by_target(participant_id=PID)[theme] == 25
    assert result_repo.get_by_plan_item(participant_id=PID, plan_item_id=item.id).id == original.id
    assert results.theme_requires_actual_minutes(participant_id=PID, study_target_id=theme)
    assert [g.id for g in GoalRepository(db).list_active_by_participant(PID)] == [goal_id]
    with connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM study_result_revisions").fetchone()[0] == 2
    assert target_repo.get_by_id(PID, theme).continue_after_time_goal == continue_after


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_theme_result_change_during_generation_preserves_prior_plan(tmp_path, monkeypatch, mode):
    from domain.enums import StudyResultStatus
    from repositories.study_result_repository import StudyResultRepository
    from services.study_result_service import StudyResultService

    db, theme = _theme_only_database(tmp_path, mode)
    mock_sdk(monkeypatch, lambda p: {"allocations": p["reference_allocations"]})
    initial = generate(db).plan
    item = items(db, initial)[0]
    now = item.end_at or NOW + timedelta(minutes=10)
    def decide(payload):
        StudyResultService(db_path=db).record(participant_id=PID, plan_item_id=item.id,
            status=StudyResultStatus.COMPLETED, actual_minutes=30, now=now)
        return {"allocations": payload["reference_allocations"]}
    calls = mock_sdk(monkeypatch, decide)
    with pytest.raises(PlanningDataChangedError):
        PlanGenerationApplicationService(db_path=db).generate(
            participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now,
        )
    assert len(calls) == 1
    assert PlanRepository(db).list_by_participant(PID) == [initial]
    assert StudyResultRepository(db).get_by_plan_item(participant_id=PID, plan_item_id=item.id).actual_minutes == 30


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_continued_goal_with_new_finite_goal_and_ai_omission(tmp_path, monkeypatch, mode):
    from domain.enums import StudyResultStatus
    from services.study_result_service import StudyResultService

    db, theme = _theme_only_database(tmp_path, mode, daily_target=60, continuation=True)
    assert StudyTargetRepository(db).get_by_id(PID, theme).continue_after_time_goal is True
    goal_repo = GoalRepository(db)
    first_goal = goal_repo.create(Goal(0, PID, theme, GoalType.TEST, "30分の目標",
                                      NOW+timedelta(days=2), Importance.MEDIUM, target_minutes=30))
    mock_sdk(monkeypatch, lambda p: {"allocations": p["reference_allocations"]})
    initial = generate(db).plan
    item = items(db, initial)[0]
    now = item.end_at or NOW + timedelta(minutes=30)
    StudyResultService(db_path=db).record(participant_id=PID, plan_item_id=item.id,
                                          status=StudyResultStatus.COMPLETED, actual_minutes=30, now=now)
    service = PlanGenerationApplicationService(db_path=db)
    calls = mock_sdk(monkeypatch, lambda p: {"allocations": []})
    ongoing = service.generate(participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now).plan
    assert len(calls) == 2 and {i.study_target_id for i in items(db, ongoing)} == {theme}
    assert all(c.get("recurring") for c in calls[0]["candidates"])
    with connect(db) as conn:
        assert conn.execute("SELECT error_type FROM ai_interactions ORDER BY id DESC LIMIT 1").fetchone()[0] == "VALIDATED_REFERENCE_FALLBACK"
    new_goal = goal_repo.create(Goal(0, PID, theme, GoalType.TEST, "追加の目標",
                                     NOW+timedelta(days=4), Importance.MEDIUM, target_minutes=50))
    def decide(payload):
        assert sum(c["amount"] for c in payload["candidates"]) == 20
        assert not any(c.get("recurring") for c in payload["candidates"])
        return {"allocations": payload["reference_allocations"]}
    calls = mock_sdk(monkeypatch, decide)
    new_plan = service.generate(participant_id=PID, operation_type=PlanOperationType.REPLAN_TOMORROW, now=now).plan
    assert len(calls) == 1 and {i.study_target_id for i in items(db, new_plan)} == {theme}
    assert {g.id for g in goal_repo.list_active_by_participant(PID)} == {first_goal, new_goal}


@pytest.mark.parametrize("mode", [PlanningTimeMode.DETAILED, PlanningTimeMode.DAILY_TARGET])
@pytest.mark.parametrize("operation", [PlanOperationType.REPLAN_NOW, PlanOperationType.REPLAN_TOMORROW])
def test_archived_started_material_does_not_block_replan(tmp_path, monkeypatch, mode, operation):
    from domain.enums import StudyResultStatus
    from planning.study_result_errors import MaterialUnrecordedBlockError
    from repositories.study_result_repository import StudyResultRepository
    from services.study_result_service import StudyResultService
    from services.study_target_archive_service import StudyTargetArchiveService

    db, material = setup(tmp_path, mode, deadline=False, units=2)
    theme = StudyTargetRepository(db).create(StudyTarget(0, PID, StudyTargetKind.THEME, "英作文"))
    mock_sdk(monkeypatch, lambda payload: {"allocations": payload["reference_allocations"]})
    initial = generate(db).plan
    material_item = next(item for item in items(db, initial) if item.study_target_id == material)
    theme_item = next(item for item in items(db, initial) if item.study_target_id == theme)
    now = material_item.start_at or datetime.combine(material_item.study_date, NOW.time(), JST)
    service = StudyResultService(db_path=db)
    service.record(participant_id=PID, plan_item_id=theme_item.id, status=StudyResultStatus.COMPLETED, now=now)
    generator = PlanGenerationApplicationService(db_path=db)
    with pytest.raises(MaterialUnrecordedBlockError):
        generator.generate(participant_id=PID, operation_type=operation, now=now)
    archive = StudyTargetArchiveService(db)
    participants = ParticipantRepository(db)
    archive.archive_study_target(participant_id=PID, study_target_id=material,
                                 expected_version=participants.get_planning_data_version(PID))
    # A daily user-modified row of the removed target must not block carry-forward either.
    if mode == PlanningTimeMode.DAILY_TARGET:
        with transaction(db) as conn:
            conn.execute("UPDATE plan_items SET origin='USER_MODIFIED' WHERE id=?", (material_item.id,))
    plan = generator.generate(participant_id=PID, operation_type=operation, now=now).plan
    assert {item.study_target_id for item in items(db, plan)} == {theme}
    assert StudyResultRepository(db).get_by_plan_item(participant_id=PID, plan_item_id=theme_item.id).status == StudyResultStatus.COMPLETED
    service.correct(participant_id=PID, plan_item_id=theme_item.id, status=StudyResultStatus.NOT_DONE, now=now)
    archive.restore_study_target(participant_id=PID, study_target_id=material,
                                 expected_version=participants.get_planning_data_version(PID))
    restored = generator.generate(participant_id=PID, operation_type=PlanOperationType.INITIAL, now=now).plan
    assert material in {item.study_target_id for item in items(db, restored)}
