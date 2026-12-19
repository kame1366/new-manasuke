from datetime import datetime

import pytest

from domain.enums import (
    AttemptStage,
    AttemptStatus,
    GoalType,
    Importance,
    PlanItemOrigin,
    PlanOperationType,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    AvailableTime,
    Goal,
    LearningPolicy,
    Plan,
    PlanGenerationAttempt,
    PlanItem,
    StudyTarget,
)
from domain.time_rules import JST


@pytest.fixture
def participant_id() -> str:
    return "participant-test-001"


@pytest.fixture
def jst_datetime() -> datetime:
    return datetime(
        2026,
        10,
        3,
        10,
        0,
        tzinfo=JST,
    )


@pytest.fixture
def material_target(participant_id: str) -> StudyTarget:
    return StudyTarget(
        id=1,
        participant_id=participant_id,
        kind=StudyTargetKind.MATERIAL,
        title="数学問題集",
        unit_type=UnitType.PAGE,
        next_position=1,
        estimated_minutes_per_unit=5.0,
    )


@pytest.fixture
def theme_target(participant_id: str) -> StudyTarget:
    return StudyTarget(
        id=2,
        participant_id=participant_id,
        kind=StudyTargetKind.THEME,
        title="英作文練習",
        note="自由英作文",
    )


@pytest.fixture
def goal(
    participant_id: str,
    jst_datetime: datetime,
) -> Goal:
    return Goal(
        id=1,
        participant_id=participant_id,
        study_target_id=1,
        goal_type=GoalType.TEST,
        title="数学テスト",
        deadline_at=jst_datetime,
        importance=Importance.HIGH,
    )


@pytest.fixture
def learning_policy() -> LearningPolicy:
    return LearningPolicy(
        study_target_id=1,
        purpose="数学の継続学習",
        policy_priority=Importance.HIGH,
        normal_sessions_per_week=5,
        normal_minutes=30,
        minimum_sessions_per_week=3,
        minimum_minutes=15,
    )


@pytest.fixture
def available_time() -> AvailableTime:
    return AvailableTime(
        weekday=0,
        start_minute_of_day=18 * 60,
        end_minute_of_day=20 * 60,
    )


@pytest.fixture
def plan(
    participant_id: str,
    jst_datetime: datetime,
) -> Plan:
    return Plan(
        id=1,
        participant_id=participant_id,
        version_no=1,
        created_at=jst_datetime,
        effective_from=jst_datetime,
        horizon_end=datetime(
            2026,
            10,
            10,
            0,
            0,
            tzinfo=JST,
        ),
        source_planning_data_version=0,
    )


@pytest.fixture
def plan_item(
    jst_datetime: datetime,
) -> PlanItem:
    return PlanItem(
        id=1,
        plan_id=1,
        study_target_id=1,
        start_at=jst_datetime,
        end_at=datetime(
            2026,
            10,
            3,
            10,
            30,
            tzinfo=JST,
        ),
        origin=PlanItemOrigin.SYSTEM_GENERATED,
        planned_minutes=30,
        range_start=1,
        range_end=6,
    )


@pytest.fixture
def plan_attempt(
    participant_id: str,
    jst_datetime: datetime,
) -> PlanGenerationAttempt:
    return PlanGenerationAttempt(
        id=1,
        participant_id=participant_id,
        operation_type=PlanOperationType.INITIAL,
        source_planning_data_version=0,
        status=AttemptStatus.IN_PROGRESS,
        stage=AttemptStage.FEASIBILITY,
        started_at=jst_datetime,
        updated_at=jst_datetime,
    )

def mock_workload_allocations(payload, *, only_targets=None):
    """Produce a balanced SDK response within the supplied daily study budgets."""
    import math
    from collections import defaultdict, deque
    from datetime import timedelta

    from planning.work_chunk_builder import scheduled_duration_minutes

    detailed = payload["mode"] == "DETAILED"
    queues = defaultdict(deque)
    for candidate in payload["candidates"]:
        if only_targets is None or candidate["target_id"] in only_targets:
            queues[candidate["target_id"]].append((candidate, candidate["amount"]))
    loads = defaultdict(int)
    rows = []
    for day in payload["days"]:
        daily_goal = payload["study_target_minutes_by_day"][day]
        intervals = [
            (datetime.fromisoformat(start), datetime.fromisoformat(end))
            for start, end in payload["free_slots"] if start[:10] == day
        ] if detailed else [(None, None)]
        previous_end = None
        continuous = 0
        daily_load = 0
        for start, end in intervals:
            cursor = start
            if detailed and previous_end is not None and start - previous_end >= timedelta(minutes=5):
                continuous = 0
            while daily_load < daily_goal:
                ordered = sorted(
                    (target for target in queues if queues[target]),
                    key=lambda target: (not queues[target][0][0]["required"], loads[target], target),
                )
                selected = None
                for target in ordered:
                    c, remaining = queues[target][0]
                    if c["deadline"] and day > c["deadline"]:
                        continue
                    unit = c["minutes_per_unit"]
                    available = daily_goal - daily_load
                    limit = max(60, math.ceil(unit))
                    # Pack up to 60 minutes, starting a new block when necessary.
                    for pause in (0, 5):
                        capacity = min(available, limit if pause or not continuous else max(0, 60 - continuous))
                        earliest = cursor
                        if detailed:
                            if previous_end is not None and pause:
                                earliest = max(earliest, previous_end + timedelta(minutes=pause))
                            if c.get("not_before"):
                                earliest = max(earliest, datetime.fromisoformat(c["not_before"]))
                            finish = min(end, datetime.fromisoformat(c["finish_before"])) if c.get("finish_before") else end
                            capacity = min(capacity, int((finish - earliest).total_seconds() // 60))
                        quantity = min(remaining, max(0, math.floor(capacity / unit + 1e-9)))
                        while quantity:
                            minutes = scheduled_duration_minutes(quantity * unit) if detailed else math.ceil(quantity * unit)
                            if minutes <= capacity:
                                break
                            quantity -= 1
                        if quantity:
                            selected = target, c, remaining, quantity, minutes, pause, earliest
                            break
                    if selected:
                        break
                if selected is None:
                    break
                target, c, remaining, quantity, minutes, pause, earliest = selected
                rows.append(dict(
                    day=day, candidate_id=c["id"], study_target_id=target,
                    amount=quantity, reason="balance", review_minutes=0, review_from=None,
                    break_before_minutes=pause,
                ))
                queues[target].popleft()
                if remaining > quantity:
                    queues[target].appendleft((c, remaining - quantity))
                daily_load += minutes
                loads[target] += minutes
                continuous = minutes if pause else continuous + minutes
                if detailed:
                    cursor = previous_end = earliest + timedelta(minutes=minutes)
    return rows


@pytest.fixture
def mock_day_planning(monkeypatch):
    """SDK mock for existing UI/regression tests; no external requests."""
    import json
    from types import SimpleNamespace

    from config import Settings

    calls = []

    def parse(**kwargs):
        payload = json.loads(kwargs["input"])
        calls.append(payload)
        allocations = mock_workload_allocations(payload)
        return SimpleNamespace(status="completed", output_parsed={"allocations": allocations}, id="mock-response")

    client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
    monkeypatch.setattr("services.plan_generation_pipeline_service.get_settings", lambda: Settings("mock-key", "mock-model", 1, 1))
    monkeypatch.setattr("services.plan_generation_pipeline_service.OpenAI", lambda **_: client)
    return calls
