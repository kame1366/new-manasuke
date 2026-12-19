from __future__ import annotations

from collections.abc import Iterable


class AIGenerationError(RuntimeError):
    """
    OpenAI API呼び出しそのものが
    成功しなかった場合。
    """


class AIOutputInvalidError(AIGenerationError):
    """
    AIのStructured Outputが
    Manasuke Domainとして不正な場合。
    """


class AIInteractionAlreadyRunningError(
    AIGenerationError
):
    """
    同じparticipantで同じAI operationが
    すでにRUNNINGの場合。
    """


class PlanningDataChangedError(
    AIGenerationError
):
    """
    AI処理中にSource Dataが変更されたため、
    staleなAI結果を保存できない場合。
    """

class AIConfigurationError(AIGenerationError):
    """Required planning API configuration is invalid or unavailable."""


class AIRequestTimeoutError(AIGenerationError):
    """The planning API request timed out."""


class AIPlacementInvalidError(AIOutputInvalidError):
    """An otherwise parsed allocation cannot be placed safely."""


class AITargetCoverageError(AIOutputInvalidError):
    """A weekly allocation omitted registered targets with remaining work."""

    def __init__(self, missing_target_ids: Iterable[int]) -> None:
        self.missing_target_ids = tuple(sorted(missing_target_ids))
        super().__init__(
            f"Allocation omitted study targets: {', '.join(map(str, self.missing_target_ids))}. "
            "Include at least one allocation for each of these registered targets."
        )


class AIStudyBreakError(AIOutputInvalidError):
    """The generated schedule leaves insufficient recovery time."""


class AIStudyWorkloadError(AIOutputInvalidError):
    """The allocation underuses a feasible study-time target or overloads optional work."""
