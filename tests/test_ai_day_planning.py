import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from openai import APITimeoutError

from ai.errors import AIGenerationError, AIOutputInvalidError, PlanningDataChangedError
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
from domain.time_rules import JST, to_db_utc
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


def row(payload, c, day, amount=None, review=0, reference=None):
    return dict(
        day=payload["days"][day],
        candidate_id=c["id"],
        study_target_id=c["target_id"],
        amount=c["amount"] if amount is None else amount,
        reason="deadline" if c["actual_deadline"] else "balance",
        review_minutes=review,
        review_from=reference,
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
        with pytest.raises(AIOutputInvalidError):
            generate(db)
        assert len(calls) == 2
        assert not PlanRepository(db).list_by_participant(PID)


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
        return {
            "allocations": [
                row(p, required[0], 0),
                row(p, required[1], 1, review=5, reference=required[0]["id"]),
            ]
        }

    mock_sdk(monkeypatch, decide)
    plan = generate(db).plan
    a, b = items(db, plan)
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


def test_empty_work_is_audited_as_skipped_without_calling_api(tmp_path, monkeypatch):
    db, target = setup(tmp_path, PlanningTimeMode.UNSPECIFIED, deadline=False, units=4)
    with transaction(db) as conn:
        conn.execute("UPDATE study_targets SET next_position=5 WHERE id=?", (target,))
    calls = mock_sdk(monkeypatch, lambda p: pytest.fail("completed work must skip API"))
    result = generate(db)
    assert result.succeeded and not items(db, result.plan)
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
    calls = mock_sdk(
        monkeypatch, lambda p: {"allocations": [row(p, p["candidates"][0], 6)]}
    )
    with pytest.raises(AIOutputInvalidError):
        generate(db, PlanOperationType.REPLAN_TOMORROW)
    assert len(calls) == 2
    status = PlanVersionStatusService(db).get_status(participant_id=PID, now=NOW)
    assert status.active_plan.id == current.id and status.next_plan.id == future.id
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
