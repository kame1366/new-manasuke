from __future__ import annotations

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
)

from domain.enums import Importance


class LearningPolicyProposal(
    BaseModel
):
    """
    OpenAI Structured Outputの
    StudyTarget 1件分の学習メタデータ。

    これはAI transport schemaであり、
    最終Domain Modelではない。
    """

    model_config = ConfigDict(
        extra="forbid",
    )

    study_target_id: int = Field(
        gt=0,
    )

    purpose: str = Field(
        min_length=1,
        max_length=240,
    )

    policy_priority: Importance

class LearningPolicyOutput(
    BaseModel
):
    """
    AI①全体のStructured Output。
    """

    model_config = ConfigDict(
        extra="forbid",
    )

    policies: list[
        LearningPolicyProposal
    ] = Field(
        min_length=1,
    )