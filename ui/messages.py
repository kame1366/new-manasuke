from __future__ import annotations

from collections.abc import Mapping

from ai.errors import (
    AIConfigurationError,
    AIGenerationError,
    AIOutputInvalidError,
    AIRequestTimeoutError,
    AIStudyBreakError,
    AIStudyWorkloadError,
    AITargetCoverageError,
    PlanningDataChangedError,
)
from planning.attempt_errors import (
    AttemptAlreadyRunningError,
    DeadlineSelectionInfeasibleError,
    PlanValidationFailedError,
)
from planning.plan_item_lifecycle_errors import (
    PlanItemMutationNotAllowedError,
)
from planning.study_result_errors import (
    MaterialUnrecordedBlockError,
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
)


def user_message_for_exception(
    exc: Exception,
    *, target_names: Mapping[int, str] | None = None,
    has_existing_plan: bool = False,
) -> str:
    from planning.replan_rules import UserModifiedConflictError
    from services.plan_generation_pipeline_service import SchedulingFailedError

    if isinstance(exc, SchedulingFailedError):
        return str(exc)
    if isinstance(exc, UserModifiedConflictError):
        return "変更した予定を今の条件で引き継げません。予定や学習内容を見直してください。"

    if isinstance(
        exc,
        MaterialUnrecordedBlockError,
    ):
        return (
            "完了を記録する予定を選べます。未記録のまま作り直すこともできます。"
        )

    if isinstance(
        exc,
        AttemptAlreadyRunningError,
    ):
        return (
            "学習計画を作成しています。"
            "作成状況を学習計画で確認してください。"
        )

    if isinstance(
        exc,
        DeadlineSelectionInfeasibleError,
    ):
        return (
            "選択した期限条件では計画を作成できませんでした。"
            + exc.details
            + "期限の条件を選び直すか、学習内容・勉強できる時間を見直してください。"
        )

    if isinstance(
        exc,
        PlanItemMutationNotAllowedError,
    ):
        return (
            "この予定は現在の状態では変更できません。"
        )

    if isinstance(
        exc,
        StudyResultAlreadyExistsError,
    ):
        return (
            "この予定にはすでに実績があります。"
            "学習結果の記録は1回のみです。"
        )

    if isinstance(
        exc,
        StudyResultCorrectionLockedError,
    ):
        return (
            "この実績の後に別の実績が記録されているため、"
            "現在は修正できません。"
        )

    if isinstance(
        exc,
        PlanningDataChangedError,
    ):
        return (
            "他の操作で学習内容・時間設定・計画のいずれかが変更されました。"
            "最新の状態を読み込み直して、もう一度試してください。"
        )

    if isinstance(
        exc,
        PlanValidationFailedError,
    ):
        return (
            "変更後の計画が条件を満たさないため、"
            "保存できませんでした。"
        )

    if isinstance(exc, AIStudyWorkloadError):
        return (
            "学習時間の目安と実行可能な学習量に合う計画案を取得できませんでした。"
            + ("既存の計画を保持しています。" if has_existing_plan else "")
            + "もう一度お試しください。"
        )

    if isinstance(exc, AIStudyBreakError):
        return (
            "休憩を確保できる学習計画案を取得できませんでした。"
            "学習量や学習できる時間を確認して、もう一度お試しください。"
        )

    if isinstance(exc, AITargetCoverageError):
        names = [target_names[target_id] for target_id in exc.missing_target_ids
                 if target_names and target_id in target_names]
        missing = f"予定を割り当てられなかった学習内容は「{'、'.join(names)}」です。" if names else ""
        return (
            "すべての学習内容に予定を割り当てる計画を作れませんでした。"
            + missing
            + ("既存の計画を保持しています。" if has_existing_plan else "")
            + "学習内容や勉強できる時間を見直し、もう一度お試しください。"
        )

    if isinstance(
        exc,
        AIOutputInvalidError,
    ):
        return (
            "AIから有効な計画案を取得できませんでした。"
            "もう一度試してください。"
        )

    if isinstance(exc, AIConfigurationError):
        return "計画生成用AIの設定を確認する必要があります。開発者へ連絡してください。"

    if isinstance(exc, AIRequestTimeoutError):
        return "AIの応答が時間内に届きませんでした。もう一度試してください。"

    if isinstance(
        exc,
        AIGenerationError,
    ):
        return (
            "AIとの通信に失敗しました。"
            "もう一度試してください。"
        )

    return (
        "処理中にエラーが発生しました。"
        "同じ操作を繰り返しても解決しない場合は、"
        "開発者へ連絡してください。"
    )
