from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, time, timedelta

from domain.models import PlanItem, StudyTarget
from domain.time_rules import to_jst
from services.remaining_study_service import RequestedTime, study_date
from ui.chat_scope import normalize
from ui.formatters import format_plan_item_work

_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)")
_MONTH_DAY = re.compile(r"(?<![\d/])(\d{1,2})[/月](\d{1,2})(?:日)?(?![\d/])")
_WEEKDAY = re.compile(r"([月火水木金土日])曜")
_BARE_DAY = re.compile(
    r"(?:今日|明日|明後日|あした|あさって|[月火水木金土日]曜日?)(?:に|へ)?"
)
_TIME = re.compile(
    r"(?<!\d)(午前|午後)?\s*(\d{1,2})(?:時(?:(\d{1,2})分|(半))?|:(\d{2}))\s*(以降|から)?"
)
_EDIT = re.compile(
    r"(?:ずら|移(?:す|し|せ|動|したい)|回(?:す|し|せ)|リスケ|延期|繰り下げ|"
    r"変更(?:したい|して|でき|する)|変え(?:て|たい|られ)|"
    r"(?:短|長)く(?:して|でき|したい|する))"
)
_TIME_CONFLICT = re.compile(
    r"時間的に|時間(?:が|を|の)?(?:足りな|取れな|とれな|なく|ない)|"
    r"都合が(?:悪|つかな)|予定が(?:入|重な)|同じ時間に"
)
_FUTURE_CONFLICT = re.compile(
    r"(?:明日|明後日|あした|あさって|\d{1,2}[/月]\d{1,2}).{0,100}"
    r"(?:できな(?:い|さそう)|できそうにない|無理そう|間に合わな|取り組めな)"
)
_DATE_PART = r"(?:明後日|明日|あさって|あした|今日|本日|来週|別の日|(?:\d{4}[-/年])?\d{1,2}[/月]\d{1,2}日?|[月火水木金土日]曜日?)"
_CLOCK_PART = r"(?:(?:午前|午後)?\s*\d{1,2}(?:時(?:\d{1,2}分|半)?|:[0-5]\d))"
_DESTINATION_START = re.compile(
    rf"(?:を|は)[ 、,]*(?={_DATE_PART}|{_CLOCK_PART}|\d{{1,4}}分(?:に|へ))"
)
_MARKED_DESTINATION = re.compile(
    rf"(?:{_DATE_PART}(?:[ の]*{_CLOCK_PART})?|{_CLOCK_PART})"
    r"[ ]*(?:へ|に(?!ある|入って|やる|予定|取り組)|で(?=お願い))"
)
_SHORT_EDIT = re.compile(r"(?:に(?:して|したい)|でお願い)(?:ね|します)?[。!? ]*$")
_MINUTES = re.compile(r"(?<![時\d])(\d{1,4})\s*分(?:間)?(?=に|へ|だけ|で|$)")
_CLOCK_RANGE = re.compile(rf"{_CLOCK_PART}\s*[~〜～－-]\s*({_CLOCK_PART})")


@dataclass(frozen=True)
class ScheduleRequest:
    source: str
    destination: date | None = None
    clock: RequestedTime | None = None
    minutes: int | None = None
    needs_date: bool = False


def _requested_day(text: str, today: date, *, source: bool = False) -> date | None:
    match = _ISO_DATE.search(text)
    if match:
        return date(*map(int, match.groups()))
    match = _MONTH_DAY.search(text)
    if match:
        month, day = map(int, match.groups())
        if source:
            # The displayed plan can straddle New Year.
            possible = []
            for year in (today.year, today.year + 1, today.year - 1):
                if not 1 <= year <= 9999:
                    continue
                try:
                    possible.append(date(year, month, day))
                except ValueError:
                    continue
            if possible:
                return min(possible, key=lambda value: abs(value - today))
        value = date(today.year, month, day)
        return (
            date(today.year + 1, month, day) if value < today and not source else value
        )
    if source and ("昨日" in text or "きのう" in text):
        return today - timedelta(days=1)
    if "明後日" in text or "あさって" in text:
        return today + timedelta(days=2)
    if "明日" in text or "あした" in text:
        return today + timedelta(days=1)
    match = _WEEKDAY.search(text)
    if match:
        chosen = "月火水木金土日".index(match[1])
        distance = (chosen - today.weekday()) % 7 or 7
        return today + timedelta(days=distance)
    if "今日" in text or "本日" in text:
        return today
    return None


def _requested_time(text: str) -> RequestedTime | None:
    match = _TIME.search(text)
    if match is None:
        return None
    period, hour, minutes, half, colon_minutes, lower_bound = match.groups()
    value = int(hour)
    if period and 1 <= value <= 12:
        value = value % 12 + (12 if period == "午後" else 0)
    minute = 30 if half else int(minutes or colon_minutes or 0)
    return RequestedTime(time(value, minute), at_or_after=bool(lower_bound))


def requested_minutes(text: str) -> int | None:
    clocks_removed = _TIME.sub("", text)
    match = _MINUTES.search(clocks_removed.rstrip("。!? "))
    return int(match[1]) if match else None


def wants_schedule_change(text: str) -> bool:
    return bool(
        _EDIT.search(text)
        or _FUTURE_CONFLICT.search(text)
        or (
            _SHORT_EDIT.search(text)
            and (
                _MARKED_DESTINATION.search(text) or requested_minutes(text) is not None
            )
        )
        or (
            _TIME_CONFLICT.search(text)
            and re.search(
                r"どう|できな|無理|間に合|回|調整|厳し|変更|できそうにない", text
            )
        )
    )


def has_bare_schedule_reference(text: str) -> bool:
    remainder = re.sub(_DATE_PART, "", _TIME.sub("", text))
    return remainder != text and bool(
        re.fullmatch(r"[ のはがをへに。、,!?~〜～「」]*", remainder)
    )


def parse_schedule_request(text: str, today: date) -> ScheduleRequest:
    if not (_EDIT.search(text) or _SHORT_EDIT.search(text)):
        return ScheduleRequest(text)
    separator = _DESTINATION_START.search(text)
    if separator:
        source, destination = text[: separator.start()], text[separator.end() :]
    elif marked := _MARKED_DESTINATION.search(text):
        source = text[: marked.start()] + " " + text[marked.end() :]
        destination = marked[0]
    else:
        source, destination = text, ""
    day = _requested_day(destination, today)
    return ScheduleRequest(
        source,
        day,
        _requested_time(destination),
        requested_minutes(text),
        "来週" in destination and day is None,
    )


def _name(text: str) -> str:
    return re.sub(r"[の\s・「」『』]", "", normalize(text).casefold())


def schedule_candidates(
    text: str,
    *,
    today: date,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    reference_id: int | None = None,
    restrict_ids: tuple[int, ...] = (),
    allow_date_or_time_only: bool = False,
) -> list[PlanItem]:
    available = [
        item
        for item in items
        if not item.is_cancelled
        and item.study_target_id in targets
        and (not restrict_ids or item.id in restrict_ids)
    ]
    # Strip a closing time before parsing the start of a displayed time range.
    clock_range = _CLOCK_RANGE.search(text)
    requested = _requested_time(text)
    end = _requested_time(clock_range[1]) if clock_range else None
    day = _requested_day(text, today, source=True)
    if day is not None:
        available = [item for item in available if study_date(item) == day]
    if requested is not None:
        available = [
            item
            for item in available
            if item.start_at is not None
            and to_jst(item.start_at).time() == requested.start
            and (
                end is None
                or (item.end_at is not None and to_jst(item.end_at).time() == end.start)
            )
        ]
    key = _name(text)
    matched = []
    for item in available:
        target = targets[item.study_target_id]
        names = [
            _name(value)
            for value in (
                target.title,
                item.work_description_for(target),
                format_plan_item_work(item=item, target=target),
            )
            if value
        ]
        scores = [len(name) for name in names if name and name in key]
        if scores:
            matched.append((max(scores), item))
    if matched:
        best = max(score for score, _ in matched)
        return [item for score, item in matched if score == best]
    if reference_id is not None:
        reference = [item for item in available if item.id == reference_id]
        if reference:
            return reference
    if allow_date_or_time_only and (day is not None or requested is not None):
        return available
    return []
