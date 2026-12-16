from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

import streamlit as st

from domain.enums import StudyResultStatus
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.time_rules import to_jst
from planning.plan_item_lifecycle_errors import PlanItemAlreadyChangedError
from repositories.study_result_repository import StudyResultRepository
from services.plan_version_status_service import PlanVersionStatusService
from services.remaining_study_service import (
    RemainingPlanChange,
    RemainingStudyError,
    RemainingStudyService,
    RequestedTime,
    remaining_work,
    study_date,
)
from ui.formatters import format_plan_item_work, format_time

logger = logging.getLogger(__name__)

_ADJUST = "残りを調整する"
_TODAY = "今日もう少し進める"
_MOVE = "別の日に回す"
_SPLIT = "今日と別の日に分ける"
_CHANGE_DAY = "別の日を指定する"
_SKIP = "今は調整しない"
_APPLY = "反映する"
_CANCEL = "キャンセル"
_REFLECT = "振り返る"
_SKIP_REFLECTION = "今は振り返らない"
_DONE_FOR_TODAY = "今日はここまで"
_REFLECTION_QUESTION = "今日の勉強を振り返ってみよう。今日の勉強で気づいたことや、次に活かせそうなことはある？"
_SPLIT_POSITION = re.compile(r"(\d+)\s*(?:ページ|問|章|節|単元)?\s*まで")
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)")
_MONTH_DAY = re.compile(r"(?<![\d/])(\d{1,2})[/月](\d{1,2})(?:日)?(?![\d/])")
_WEEKDAY = re.compile(r"([月火水木金土日])曜")
_DESTINATION_WORDS = re.compile(
    r"回す|回したい|移す|移したい|にする|にしたい|なら|でお願い"
)
_BARE_DAY = re.compile(
    r"(?:今日|明日|明後日|あした|あさって|[月火水木金土日]曜日?)(?:に|へ)?"
)
_TIME = re.compile(
    r"(?<!\d)(午前|午後)?\s*(\d{1,2})(?:時(?:(\d{1,2})分|(半))?|:(\d{2}))\s*(以降|から)?"
)

_ADJUSTMENT_ACTIONS = {
    _ADJUST,
    _TODAY,
    _MOVE,
    _SPLIT,
    _CHANGE_DAY,
    _SKIP,
    _APPLY,
    _CANCEL,
}


@dataclass(frozen=True)
class ChatChoices:
    topic: str
    labels: tuple[str, ...]
    token: str


def _state_prefix(participant_id: str) -> str:
    return f"manasuke_chat_{participant_id}_companion_"


def is_current_choice(participant_id: str, choices: ChatChoices) -> bool:
    return choices == st.session_state.get(
        _state_prefix(participant_id) + choices.topic + "_choices"
    )


@dataclass(frozen=True)
class _Adjustment:
    item_id: int
    can_split: bool
    requested_day: date | None
    requested_time: RequestedTime | None = None
    phase: str = "offer"
    split_after: int | None = None
    proposal: RemainingPlanChange | None = None


def _requested_day(text: str, today: date) -> date | None:
    match = _ISO_DATE.search(text)
    if match:
        return date(*map(int, match.groups()))
    match = _MONTH_DAY.search(text)
    if match:
        month, day = map(int, match.groups())
        value = date(today.year, month, day)
        return date(today.year + 1, month, day) if value < today else value
    if "明後日" in text or "あさって" in text:
        return today + timedelta(days=2)
    if "明日" in text or "あした" in text:
        return today + timedelta(days=1)
    match = _WEEKDAY.search(text)
    if match:
        chosen = "月火水木金土日".index(match[1])
        distance = (chosen - today.weekday()) % 7 or 7
        return today + timedelta(days=distance)
    if "今日" in text:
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


def _can_read_destination(state: _Adjustment, text: str, *, report: bool) -> bool:
    if state.phase == "split" and _SPLIT_POSITION.search(text):
        return True
    if report or state.phase not in {"date", "split", "choose", "confirm"}:
        return False
    if _DESTINATION_WORDS.search(text):
        return True
    # The reply can be just a date, a time, or both. An incidental mention of
    # a day in unrelated text does not replace an adjustment.
    remainder = text
    for pattern in (_ISO_DATE, _MONTH_DAY, _BARE_DAY, _TIME):
        remainder = pattern.sub("", remainder)
    return remainder != text and bool(
        re.fullmatch(r"[の、,。!！\s]*(?:(?:頃|ごろ|に|で)(?:お願いします)?)?[。!！\s]*", remainder)
    )


class ChatCompanion:
    def __init__(
        self,
        *,
        db_path: Path,
        participant_id: str,
        reply: Callable[[str, ChatChoices | None], None],
    ) -> None:
        self._db_path = db_path
        self._participant_id = participant_id
        self._reply = reply
        self._prefix = _state_prefix(participant_id)
        self._remaining = RemainingStudyService(db_path)

    def after_record(
        self,
        item: PlanItem,
        target: StudyTarget,
        result: StudyResult,
        *,
        now: datetime,
        text: str,
    ) -> None:
        if result.status == StudyResultStatus.COMPLETED:
            self._offer_reflection(now=now, item_id=item.id)
            return
        work = remaining_work(item, target, result)
        today = to_jst(now).date()
        if work is None or target.archived_at is not None or study_date(item) > today:
            return
        active_plan = (
            PlanVersionStatusService(self._db_path)
            .get_status(
                participant_id=self._participant_id,
                now=now,
            )
            .active_plan
        )
        if active_plan is None or active_plan.id != item.plan_id:
            return
        try:
            requested_day = _requested_day(text, today)
        except ValueError:
            requested_day = None
        try:
            requested_time = _requested_time(text)
        except ValueError:
            requested_time = None
        self._set_adjustment(
            _Adjustment(
                item_id=item.id,
                can_split=work.range_start is not None
                and work.range_end is not None
                and work.range_start < work.range_end,
                requested_day=requested_day,
                requested_time=requested_time,
            )
        )
        self._offer(
            "adjustment",
            "残りの進め方を決めたくなったら、ここから選べるよ。",
            _ADJUST,
        )

    def has_adjustment(self) -> bool:
        return st.session_state.get(self._prefix + "adjustment_choices") is not None

    def adjustment_item_id(self) -> int | None:
        state = st.session_state.get(self._prefix + "adjustment")
        return state.item_id if state is not None else None

    def offer_move(
        self, item: PlanItem, target: StudyTarget, message: str, *, now: datetime
    ) -> None:
        state = st.session_state.get(self._prefix + "adjustment")
        if state is not None and state.proposal is not None:
            self._reply("確認待ちの案があるよ。先に「反映する」か「キャンセル」を選んでね。", None)
            return
        try:
            day = _requested_day(message, to_jst(now).date())
            requested_time = _requested_time(message)
            result = StudyResultRepository(self._db_path).get_by_plan_item(
                participant_id=self._participant_id, plan_item_id=item.id
            )
        except (ValueError, sqlite3.Error):
            self._reply("予定を確認できなかったよ。希望の日付を教えてくれる？", None)
            return
        work = remaining_work(item, target, result) if result else None
        if work is None:
            self._reply(
                "「学習計画」でその予定を確認できるよ。今日の予定で取り組めなかった分は、"
                "実績を記録すると残りの調整を選べるよ。",
                None,
            )
            return
        adjustment = _Adjustment(
            item_id=item.id,
            can_split=work.range_start is not None
            and work.range_end is not None
            and work.range_start < work.range_end,
            requested_day=day,
            requested_time=requested_time,
        )
        if day is None and "来週" in message:
            self._set_adjustment(replace(adjustment, phase="date"))
            self._offer("adjustment", "来週のどの日付に回したい？", _CANCEL)
            return
        self._make_proposal(adjustment, now, destination=day)

    def may_read_destination(self, message: str, *, now: datetime, report: bool) -> bool:
        state = st.session_state.get(self._prefix + "adjustment")
        if state is None or message.startswith("/") or not _can_read_destination(
            state, message, report=report
        ):
            return False
        try:
            return bool(
                _requested_day(message, to_jst(now).date())
                or _requested_time(message)
                or (state.phase == "split" and _SPLIT_POSITION.search(message))
            )
        except ValueError:
            return True

    def handle_text(
        self, message: str, *, now: datetime, report: bool = False,
        read_destination: bool = True,
    ) -> bool:
        text = message.strip().rstrip("。！! ").removeprefix("/")
        if text in {_DONE_FOR_TODAY, "今日はここまでにする", "今日はここまでにします"}:
            if not self._offer_reflection(now=now, item_id=None):
                self._reply("今日はここまでだね。おつかれさま。", None)
            return True
        if text == _REFLECT or re.fullmatch(
            r"(?:今日の(?:勉強|学習)を)?振り返(?:りたい|りをしたい)(?:です)?", text
        ):
            self._clear_choices("reflection")
            if not st.session_state.get(self._prefix + "reflecting"):
                st.session_state[self._prefix + "reflecting"] = True
                self._reply(_REFLECTION_QUESTION, None)
            return True
        if text == _SKIP_REFLECTION:
            self._clear_choices("reflection")
            st.session_state.pop(self._prefix + "reflecting", None)
            self._reply("了解。今日はここまでだね。おつかれさま。", None)
            return True

        state = st.session_state.get(self._prefix + "adjustment")
        if text in _ADJUSTMENT_ACTIONS or (
            state is not None
            and (
                text.startswith((f"{_ADJUST} ", f"{_MOVE} "))
                or re.fullmatch(
                    r"(?:明日|明後日|あした|あさって)(?:に|へ)(?:回す|回したい|移す|移したい|お願いします)?",
                    text,
                )
            )
        ):
            self._handle_adjustment(text, state, now)
            return True

        if st.session_state.get(self._prefix + "reflecting") and not message.startswith(
            "/"
        ):
            st.session_state.pop(self._prefix + "reflecting", None)
            if any(
                phrase in text
                for phrase in ("思いつか", "わからな", "分からな", "特にな", "ないです")
            ) or text in {"ない", "なし"}:
                self._reply(
                    "教えてくれてありがとう。今日もお疲れ様！", None
                )
            else:
                quote = text[:80] + ("…" if len(text) > 80 else "")
                self._reply(
                    f"なるほど！「{quote}」と感じたんだね。教えてくれてありがとう。今日もお疲れ様！", None
                )
            return True

        if (
            state is not None
            and read_destination
            and not message.startswith("/")
            and _can_read_destination(state, text, report=report)
        ):
            today = to_jst(now).date()
            try:
                day = _requested_day(text, today)
                requested_time = _requested_time(text)
            except ValueError:
                self._reply("日付や時刻を確認して、もう一度送ってね。", None)
                return True
            split = _SPLIT_POSITION.search(text) if state.phase == "split" else None
            if (not report or split is not None) and (
                split is not None or day is not None or requested_time is not None
            ):
                state = replace(
                    state, requested_time=requested_time or state.requested_time
                )
                if state.phase == "split" and split is None:
                    self._set_adjustment(replace(state, requested_day=day))
                    self._reply("今日取り組みたい最後の位置を教えてね。", None)
                    return True
                split_after = int(split[1]) if split else state.split_after
                if split_after is not None and day == today:
                    day = state.requested_day if state.requested_day != today else None
                self._make_proposal(
                    state,
                    now,
                    destination=day or state.requested_day,
                    split_after=split_after,
                )
                return True
        return False

    def _set_adjustment(self, state: _Adjustment) -> None:
        st.session_state[self._prefix + "adjustment"] = state

    def _offer(self, topic: str, text: str, *labels: str) -> None:
        choices = ChatChoices(topic, labels, uuid4().hex)
        st.session_state[self._prefix + topic + "_choices"] = choices
        self._reply(text, choices)

    def _clear_choices(self, topic: str) -> None:
        st.session_state.pop(self._prefix + topic + "_choices", None)

    def _offer_reflection(self, *, now: datetime, item_id: int | None) -> bool:
        if st.session_state.get(self._prefix + "reflecting"):
            return True
        try:
            offered = StudyResultRepository(self._db_path).claim_reflection_offer(
                participant_id=self._participant_id,
                now=now,
                completed_item_id=item_id,
            )
        except sqlite3.Error:
            logger.exception("Could not check the daily chat reflection offer")
            return False
        if not offered:
            return False
        self._offer(
            "reflection",
            "今日はここまでだね。よければ、今日の勉強を少し振り返ってみる？",
            _REFLECT,
            _SKIP_REFLECTION,
        )
        return True

    def _choose(self, state: _Adjustment, reply: str) -> None:
        self._set_adjustment(
            replace(state, phase="choose", proposal=None, split_after=None)
        )
        options = [_TODAY, _MOVE]
        if state.can_split:
            options.append(_SPLIT)
        self._offer("adjustment", reply, *options, _SKIP)

    def _handle_adjustment(
        self, text: str, state: _Adjustment | None, now: datetime
    ) -> None:
        if state is None:
            self._reply(
                "反映できる案はないよ。"
                if text == _APPLY
                else "今は調整する残りの作業が見つからなかったよ。",
                None,
            )
            return

        today = to_jst(now).date()
        if text in {_SKIP, _CANCEL}:
            self._clear_choices("adjustment")
            st.session_state.pop(self._prefix + "adjustment", None)
            self._reply("了解。保存した過去の記録は残っているよ。", None)
        elif text == _APPLY:
            self._approve(state, now)
        elif text == _CHANGE_DAY:
            self._set_adjustment(
                replace(
                    state,
                    phase="date",
                    proposal=None,
                    requested_day=None,
                    requested_time=None,
                )
            )
            self._offer(
                "adjustment",
                "希望の日付を教えてね。「明日」や「12/18」のように送れるよ。",
                _CANCEL,
            )
        elif text == _SPLIT:
            if not state.can_split:
                self._reply("この作業には、分ける位置が決まっていないよ。", None)
                return
            self._set_adjustment(replace(state, phase="split", proposal=None))
            self._offer(
                "adjustment",
                "今日取り組みたい最後の位置を教えてね。「14ページまで」と送れるよ。",
                _CANCEL,
            )
        elif text == _TODAY:
            try:
                can_continue = self._remaining.can_continue_today(
                    participant_id=self._participant_id,
                    item_id=state.item_id,
                    now=now,
                    requested_time=state.requested_time
                    if state.requested_day in {None, today}
                    else None,
                )
            except (RemainingStudyError, sqlite3.Error):
                can_continue = False
            if can_continue:
                self._clear_choices("adjustment")
                self._set_adjustment(replace(state, phase="continue", proposal=None))
                self._reply(
                    "今日の予定の中で、さっき確認した残りから進められるよ。進んだ分は「/記録の訂正」で更新できるよ。",
                    None,
                )
            else:
                self._make_proposal(
                    replace(state, requested_time=None)
                    if state.requested_day not in {None, today}
                    else state,
                    now,
                    destination=today,
                )
        elif text.startswith(_ADJUST):
            try:
                day = _requested_day(text, today)
                requested_time = _requested_time(text)
            except ValueError:
                day = requested_time = None
            state = replace(
                state,
                requested_day=day or state.requested_day,
                requested_time=requested_time or state.requested_time,
            )
            question = "残りは今日もう少し進める？ それとも別の日に回す？"
            if state.requested_day is not None and state.requested_day > today:
                question += f" 別の日に回すなら、希望の{state.requested_day:%m/%d}を確認するよ。"
            self._choose(state, question)
        else:
            try:
                day = _requested_day(text, today)
                requested_time = _requested_time(text)
            except ValueError:
                self._reply("日付や時刻を確認して、もう一度送ってね。", None)
                return
            day = day or state.requested_day
            self._make_proposal(
                replace(state, requested_time=requested_time or state.requested_time),
                now,
                destination=day if day and day > today else None,
            )

    def _make_proposal(
        self,
        state: _Adjustment,
        now: datetime,
        *,
        destination: date | None,
        split_after: int | None = None,
    ) -> None:
        try:
            change = self._remaining.propose(
                participant_id=self._participant_id,
                item_id=state.item_id,
                now=now,
                destination=destination,
                split_after=split_after,
                requested_time=state.requested_time,
            )
        except RemainingStudyError as exc:
            self._set_adjustment(
                replace(state, phase="date", proposal=None, split_after=split_after)
            )
            self._offer("adjustment", str(exc), _CHANGE_DAY, _CANCEL)
            return
        except sqlite3.Error:
            logger.exception("Could not prepare a remaining study proposal")
            self._choose(
                state, "予定を確認できなかったよ。時間をおいてもう一度試してね。"
            )
            return

        self._set_adjustment(
            replace(state, phase="confirm", proposal=change, split_after=split_after)
        )
        lines = [
            f"{study_date(change.original):%m/%d}の残りを、次の予定に入れる案だよ。"
        ]
        for task in change.replacements:
            when = f"{study_date(task):%m/%d}"
            if task.start_at is not None:
                when += f" {format_time(task.start_at)}〜{format_time(task.end_at)}"
            lines.append(
                f"- {when}　{format_plan_item_work(item=task, target=change.target)}"
            )
        if change.deadlines:
            due = "、".join(
                clock.strftime("%m/%d %H:%M")
                if clock is not None
                else day.strftime("%m/%d")
                for day, clock in change.deadlines
            )
            lines.append(f"関係する締切は{due}だよ。")
            lines.append(
                "一部の予定は、必須条件にしていない締切より後になるよ。"
                if change.after_goal_deadline
                else "今回の残りは締切までに取り組める日程だよ。"
            )
        else:
            lines.append("この範囲に設定された締切はないよ。")
        if change.exceeds_daily_target:
            lines.append("日次目安を超える日があるよ。")
        lines.append("この内容を反映する？")
        self._offer("adjustment", "\n\n".join(lines), _APPLY, _CHANGE_DAY, _CANCEL)

    def _approve(self, state: _Adjustment, now: datetime) -> None:
        if state.proposal is None:
            self._reply("反映できる案はないよ。", None)
            return
        try:
            self._remaining.approve(
                participant_id=self._participant_id, change=state.proposal, now=now
            )
        except (RemainingStudyError, PlanItemAlreadyChangedError):
            self._choose(
                state,
                "計画や記録が変わったので、この案の反映は取りやめたよ。最新の予定で選び直してね。",
            )
            return
        except sqlite3.Error:
            logger.exception("Could not apply the remaining study proposal")
            self._reply(
                "計画に反映できなかったよ。時間をおいてもう一度試してね。", None
            )
            return
        self._clear_choices("adjustment")
        st.session_state.pop(self._prefix + "adjustment", None)
        self._reply("選んだ日程に残りを反映したよ。学習計画で確認できるよ。", None)
