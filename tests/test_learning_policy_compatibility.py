from datetime import datetime

from domain.enums import (
    Importance,
    StudyTargetKind,
)
from domain.models import StudyTarget
from domain.time_rules import JST
from repositories.participant_repository import (
    ParticipantRepository,
)
from repositories.study_target_repository import (
    StudyTargetRepository,
)
from scripts.migrate import run_migrations
from services.plan_generation_pipeline_service import (
    PlanGenerationPipelineService,
)


def test_missing_saved_policy_uses_nonconstraining_default(
    tmp_path,
):
    db_path = tmp_path / "test.db"
    run_migrations(db_path)

    ParticipantRepository(db_path).create(
        "participant-a",
        datetime(
            2026,
            10,
            5,
            9,
            0,
            tzinfo=JST,
        ),
    )

    StudyTargetRepository(db_path).create(
        StudyTarget(
            id=0,
            participant_id="participant-a",
            kind=StudyTargetKind.THEME,
            title="英作文",
        )
    )

    source = PlanGenerationPipelineService(
        db_path=db_path,
    )._load_source_data("participant-a")

    assert len(source.learning_policies) == 1
    policy = source.learning_policies[0]
    assert policy.purpose == "英作文"
    assert policy.policy_priority == Importance.MEDIUM
    assert policy.normal_minutes == 0
    assert policy.minimum_minutes == 0
    assert policy.normal_sessions_per_week == 0
    assert policy.minimum_sessions_per_week == 0
