from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime

from domain.models import AvailableTime, ExtraAvailableTime


def has_available_time(
    weekly_times: Sequence[AvailableTime],
    extra_times: Iterable[ExtraAvailableTime],
    *,
    now: datetime,
) -> bool:
    return bool(weekly_times) or any(
        event.end_at > now for event in extra_times
    )
