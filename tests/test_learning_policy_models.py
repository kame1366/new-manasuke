import pytest
from pydantic import ValidationError

from ai.learning_policy_models import (
    LearningPolicyOutput,
    LearningPolicyProposal,
)
from domain.enums import Importance


def valid_policy():
    return {
        "study_target_id": 1,
        "purpose": "数学の理解を進める",
        "policy_priority": (
            Importance.HIGH
        ),
    }


def test_valid_learning_policy_proposal():
    proposal = (
        LearningPolicyProposal(
            **valid_policy()
        )
    )

    assert (
        proposal.study_target_id
        == 1
    )

    assert (
        proposal.policy_priority
        == Importance.HIGH
    )

def test_time_budget_fields_are_not_part_of_ai_output():
    payload = valid_policy()
    payload["normal_minutes"] = 30

    with pytest.raises(
        ValidationError
    ):
        LearningPolicyProposal(
            **payload
        )


def test_unknown_fields_are_rejected():
    payload = valid_policy()

    payload[
        "unexpected"
    ] = "value"

    with pytest.raises(
        ValidationError
    ):
        LearningPolicyProposal(
            **payload
        )


def test_output_requires_at_least_one_policy():
    with pytest.raises(
        ValidationError
    ):
        LearningPolicyOutput(
            policies=[]
        )


def test_output_accepts_policy_list():
    output = LearningPolicyOutput(
        policies=[
            LearningPolicyProposal(
                **valid_policy()
            )
        ]
    )

    assert len(
        output.policies
    ) == 1