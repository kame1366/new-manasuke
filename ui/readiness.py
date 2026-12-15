from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from domain.enums import PlanningTimeMode
from domain.models import AvailableTime, ExtraAvailableTime

TIME_MODE_LABELS = {
    PlanningTimeMode.DETAILED: "ちゃんと時間を設定する",
    PlanningTimeMode.DAILY_TARGET: "1日何時間勉強するかだけ指定する",
    PlanningTimeMode.UNSPECIFIED: "時間について何も聞かない",
}
DAILY_TARGET_LABEL = "全科目を合わせた1日の学習目安（分）"
SAVE_TIME_MODE_LABEL = "時間設定を保存"


def has_available_time(
    weekly_times: Sequence[AvailableTime],
    extra_times: Iterable[ExtraAvailableTime],
    *,
    now: datetime,
) -> bool:
    return bool(weekly_times) or any(
        event.end_at > now for event in extra_times
    )
