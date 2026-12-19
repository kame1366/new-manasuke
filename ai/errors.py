from __future__ import annotations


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
    """A valid placement omitted targets that could have been included."""

    def __init__(self, scheduled: int = 0, minimum: int = 0) -> None:
        self.scheduled = scheduled
        self.minimum = minimum
        super().__init__(
            f"Allocation omitted study targets: scheduled {scheduled} distinct targets, "
            f"but at least {minimum} can fit. Include more registered targets in the weekly plan."
        )


class AIStudyBreakError(AIOutputInvalidError):
    """The generated schedule leaves insufficient recovery time."""


class AIStudyWorkloadError(AIOutputInvalidError):
    """The allocation underuses a feasible study-time target or overloads optional work."""
