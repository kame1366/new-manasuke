from services.plan_generation_pipeline_service import (
    MinimumPolicyInfeasibleError,
    SourceDataIncompleteError,
)
from ui.messages import (
    user_message_for_exception,
)


def test_missing_learning_policy_has_user_facing_next_step():
    message = user_message_for_exception(
        SourceDataIncompleteError(
            "LearningPolicy must exist before "
            "Plan generation; missing=[1, 2], extra=[]"
        )
    )

    assert "学習方針が設定されていません" in message
    assert "学習設定" in message
    assert "generate_learning_policies.py" not in message


def test_minimum_policy_infeasible_has_user_facing_next_step():
    message = user_message_for_exception(
        MinimumPolicyInfeasibleError(
            "no physical work remains for StudyTarget 6"
        )
    )

    assert "最低ラインを満たせませんでした" in message
    assert "教材の残り範囲" in message
