from datetime import datetime, timedelta

from domain.enums import (
    Importance,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    LearningPolicy,
    StudyTarget,
    StudyTargetRange,
)
from domain.time_rules import JST
from planning.free_slot_builder import FreeSlot
from services.plan_generation_pipeline_service import (
    PlanGenerationPipelineService,
)


def _service(tmp_path):
    return PlanGenerationPipelineService(
        db_path=tmp_path / "minimum-policy.db",
    )


def _completed_material_target():
    return StudyTarget(
        id=6,
        participant_id="participant-a",
        kind=StudyTargetKind.MATERIAL,
        title="完了済み教材",
        unit_type=UnitType.PAGE,
        next_position=11,
        estimated_minutes_per_unit=12.0,
        ranges=[
            StudyTargetRange(
                sequence_no=0,
                start_position=1,
                end_position=10,
            )
        ],
    )


def _policy():
    return LearningPolicy(
        study_target_id=6,
        purpose="学習",
        policy_priority=Importance.HIGH,
        normal_sessions_per_week=3,
        normal_minutes=30,
        minimum_sessions_per_week=1,
        minimum_minutes=15,
    )


def _free_slot():
    start = datetime(
        2026,
        10,
        1,
        9,
        tzinfo=JST,
    )
    return FreeSlot(
        start_at=start,
        end_at=start + timedelta(minutes=60),
    )


def test_completed_material_is_excluded_from_minimum_requirements(
    tmp_path,
):
    service = _service(tmp_path)

    requirements = service._build_minimum_requirements(
        study_targets=[_completed_material_target()],
        learning_policies=[_policy()],
        free_slots=[_free_slot()],
        carried_items=[],
    )

    assert requirements == ()


def test_completed_material_does_not_reserve_minimum_capacity(
    tmp_path,
):
    service = _service(tmp_path)

    reservations = service._build_minimum_reservations(
        study_targets=[_completed_material_target()],
        learning_policies=[_policy()],
        work_segments=[],
        strict_goal_ids=set(),
        free_slots=[_free_slot()],
        carried_items=[],
        horizon_end=datetime(
            2026,
            10,
            8,
            tzinfo=JST,
        ),
    )

    assert reservations == ()


def test_incomplete_material_still_requires_minimum_policy(
    tmp_path,
):
    service = _service(tmp_path)
    target = _completed_material_target()
    target.next_position = 10

    requirements = service._build_minimum_requirements(
        study_targets=[target],
        learning_policies=[_policy()],
        free_slots=[_free_slot()],
        carried_items=[],
    )

    assert len(requirements) == 1
    assert requirements[0].study_target_id == 6
    assert requirements[0].required_distinct_days == 1

    reservations = service._build_minimum_reservations(
        study_targets=[target],
        learning_policies=[_policy()],
        work_segments=[],
        strict_goal_ids=set(),
        free_slots=[_free_slot()],
        carried_items=[],
        horizon_end=datetime(
            2026,
            10,
            8,
            tzinfo=JST,
        ),
    )

    assert len(reservations) == 1
    assert reservations[0].minutes == 15
