from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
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
    ScheduledPlanChange,
    remaining_work,
    study_date,
)
from ui.chat_motivation import START_TOPIC
from ui.chat_schedule import (
    _BARE_DAY,
    _ISO_DATE,
    _MONTH_DAY,
    _TIME,
    ScheduleRequest,
    _requested_day,
    _requested_time,
    requested_minutes,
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
_DESTINATION_WORDS = re.compile(
    r"回す|回したい|移す|移したい|にする|にしたい|なら|でお願い"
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


def is_current_confirmation(participant_id: str, choices: ChatChoices | None) -> bool:
    return (
        choices is not None and choices.topic == "adjustment"
        and _APPLY in choices.labels and is_current_choice(participant_id, choices)
    )


@dataclass(frozen=True)
class _Adjustment:
    item_id: int
    can_split: bool
    requested_day: date | None
    requested_time: RequestedTime | None = None
    phase: str = "offer"
    split_after: int | None = None
    proposal: RemainingPlanChange | ScheduledPlanChange | None = None
    scheduled: bool = False
    minutes: int | None = None
    date_only: bool = False
    suggest_minutes: bool = False


def _can_read_destination(state: _Adjustment, text: str, *, report: bool) -> bool:
    if state.phase == "split" and _SPLIT_POSITION.search(text):
        return True
    if report or state.phase not in {"date", "split", "choose", "confirm"}:
        return False
    if _DESTINATION_WORDS.search(text):
        return True
    if state.scheduled and re.fullmatch(r"\d{1,4}分(?:間)?(?:に|で|だけ)?", text):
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
        adjust: bool = False,
    ) -> None:
        if result.status == StudyResultStatus.COMPLETED:
            self._offer_reflection(now=now, item_id=item.id)
            return
        pending = st.session_state.get(self._prefix + "adjustment")
        if pending is not None and pending.proposal is not None:
            if adjust:
                self._reply("確認待ちの案があるよ。先に「反映する」か「キャンセル」を選んでね。", None)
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
        state = _Adjustment(
            item_id=item.id,
            can_split=work.range_start is not None
            and work.range_end is not None
            and work.range_start < work.range_end,
            requested_day=requested_day,
            requested_time=requested_time,
            date_only=item.start_at is None,
        )
        if adjust:
            self._choose(state, "残りをどう進める？")
            return
        self._set_adjustment(state)
        self._offer(
            "adjustment",
            "残りの進め方を決めたくなったら、ここから選べるよ。",
            _ADJUST,
        )

    def has_adjustment(self) -> bool:
        return st.session_state.get(self._prefix + "adjustment_choices") is not None

    def offer_start(self, text: str, *labels: str) -> None:
        self._offer(START_TOPIC, text, *labels)

    def clear_start(self) -> None:
        self._clear_choices(START_TOPIC)

    def is_start_action(self, label: str) -> bool:
        choices = st.session_state.get(self._prefix + START_TOPIC + "_choices")
        return choices is not None and label in choices.labels

    def adjustment_item_id(self) -> int | None:
        state = st.session_state.get(self._prefix + "adjustment")
        return state.item_id if state is not None else None

    def ask_schedule_target(self, text: str, labels: tuple[str, ...]) -> None:
        if labels:
            self._offer("schedule_target", text, *labels)
        else:
            self._clear_choices("schedule_target")
            self._reply(text, None)

    def clear_schedule_target(self) -> None:
        self._clear_choices("schedule_target")

    def offer_move(
        self, item: PlanItem, target: StudyTarget, request: ScheduleRequest, *,
        now: datetime, suggest_minutes: bool = False,
    ) -> None:
        state = st.session_state.get(self._prefix + "adjustment")
        if state is not None and state.proposal is not None:
            self._reply("確認待ちの案があるよ。先に「反映する」か「キャンセル」を選んでね。", None)
            return
        try:
            result = StudyResultRepository(self._db_path).get_by_plan_item(
                participant_id=self._participant_id, plan_item_id=item.id
            )
        except sqlite3.Error:
            self._reply("予定を確認できなかったよ。少し時間をおいて試してね。", None)
            return
        if result is None:
            if study_date(item) < to_jst(now).date() or (item.start_at and item.start_at <= now):
                self._reply(
                    "開始時刻を過ぎた予定だよ。取り組めなかった分は「/未着手」か"
                    "「/途中まで」で記録すると、残りを別の日に移せるよ。",
                    None,
                )
                return
            adjustment = _Adjustment(
                item.id, False, request.destination, request.clock,
                scheduled=True, minutes=request.minutes, date_only=item.start_at is None,
                suggest_minutes=suggest_minutes,
            )
            if request.needs_date:
                self._ask_destination(adjustment)
            else:
                self._make_proposal(
                    adjustment, now, destination=request.destination,
                    search_alternatives=(
                        request.destination is None and request.clock is None
                        and request.minutes is None
                    ),
                )
            return
        work = remaining_work(item, target, result)
        if work is None:
            self._reply(
                "その予定は完了の記録があるよ。記録を直すときは「/記録の訂正」を使ってね。",
                None,
            )
            return
        adjustment = _Adjustment(
            item_id=item.id,
            can_split=work.range_start is not None
            and work.range_end is not None
            and work.range_start < work.range_end,
            requested_day=request.destination,
            requested_time=request.clock,
            date_only=item.start_at is None,
        )
        if request.minutes is not None:
            self._reply("実績がある予定は、残りを移す日付や時刻を指定してね。", None)
            return
        if request.needs_date:
            self._ask_destination(adjustment)
            return
        self._make_proposal(adjustment, now, destination=request.destination)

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
                or (state.scheduled and requested_minutes(message) is not None)
                or (state.phase == "split" and _SPLIT_POSITION.search(message))
            )
        except ValueError:
            return True

    def handle_text(
        self, message: str, *, now: datetime, report: bool = False,
        read_destination: bool = True,
        read_reflection: bool = True,
        accept_confirmation: bool = False,
    ) -> bool:
        text = message.strip().rstrip("。！! ").removeprefix("/")
        if text in {"反映して", "反映してください", "その案でお願い", "その案でお願いします", "その案で進めて"} or (
            accept_confirmation and text in {"はい", "はい、お願い", "はい、お願いします"}
        ):
            text = _APPLY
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

        if read_reflection and st.session_state.get(self._prefix + "reflecting") and not message.startswith(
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
            minutes = requested_minutes(text) if state.scheduled else None
            if (not report or split is not None) and (
                split is not None or day is not None or requested_time is not None
                or minutes is not None
            ):
                state = replace(
                    state,
                    requested_time=requested_time or state.requested_time,
                    minutes=minutes if minutes is not None else state.minutes,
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

    def _ask_destination(self, state: _Adjustment) -> None:
        self._set_adjustment(replace(
            state, phase="date", proposal=None, requested_day=None, requested_time=None
        ))
        prompt = ("希望の日付を教えてね。" if state.date_only
                  else "希望の日付や時刻を教えてね。「12/18の18時」のように送れるよ。")
        if state.suggest_minutes:
            prompt += "予定時間を変えるときは「15分」のように送れるよ。"
        self._offer("adjustment", prompt, _CANCEL)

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
            self._reply("わかった。この変更案は取り消したよ。", None)
        elif text == _APPLY:
            self._approve(state, now)
        elif text == _CHANGE_DAY:
            self._ask_destination(state)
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
        elif text == _TODAY and not state.scheduled:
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
        elif text.startswith(_ADJUST) and not state.scheduled:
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
                destination=day if state.scheduled or (day and day > today) else None,
            )

    def _make_proposal(
        self,
        state: _Adjustment,
        now: datetime,
        *,
        destination: date | None,
        split_after: int | None = None,
        search_alternatives: bool = False,
    ) -> None:
        try:
            if state.scheduled:
                change = self._remaining.propose_scheduled(
                    participant_id=self._participant_id, item_id=state.item_id, now=now,
                    destination=destination, requested_time=state.requested_time,
                    minutes=state.minutes, search_alternatives=search_alternatives,
                )
            else:
                change = self._remaining.propose(
                    participant_id=self._participant_id, item_id=state.item_id, now=now,
                    destination=destination, split_after=split_after,
                    requested_time=state.requested_time,
                )
        except RemainingStudyError as exc:
            self._set_adjustment(
                replace(
                    state, phase="date", proposal=None, split_after=split_after,
                    requested_day=destination if state.scheduled else state.requested_day,
                    requested_time=None if state.scheduled else state.requested_time,
                )
            )
            self._offer("adjustment", str(exc), _CHANGE_DAY, _CANCEL)
            return
        except sqlite3.Error:
            logger.exception("Could not prepare a study plan proposal")
            self._reply("予定を確認できなかったよ。時間をおいてもう一度試してね。", None)
            return

        self._set_adjustment(
            replace(
                state, phase="confirm", proposal=change, split_after=split_after,
                requested_day=study_date(change.replacement) if isinstance(change, ScheduledPlanChange)
                else state.requested_day,
            )
        )
        if isinstance(change, ScheduledPlanChange):
            task = format_plan_item_work(item=change.original, target=change.target)
            lines = [
                f"「{task}」の変更案だよ。",
                f"変更前 {self._when(change.original)}",
                f"変更後 {self._when(change.replacement)}",
            ]
            if change.original.planned_minutes != change.replacement.planned_minutes:
                lines.append(f"予定時間 {change.original.planned_minutes}分 → {change.replacement.planned_minutes}分")
            if change.additional_moves:
                lines.append("教材の順番を守るため、次の予定も一緒に調整するよ。")
                for previous, updated in change.additional_moves:
                    related_task = format_plan_item_work(item=previous, target=change.target)
                    lines.append(
                        f"- {related_task}　{self._when(previous)} → {self._when(updated)}"
                    )
            if change.exceeds_daily_target:
                lines.append("変更先の日は、設定した学習時間の目安を超えるよ。")
            if change.after_goal_deadline:
                lines.append("この日程は、必須条件にしていない締切より後になるよ。")
            if change.additional_moves:
                lines.append("この内容をまとめて反映する？")
            self._offer("adjustment", "\n\n".join(lines), _APPLY, _CHANGE_DAY, _CANCEL)
            return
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
            if isinstance(state.proposal, ScheduledPlanChange):
                self._remaining.approve_scheduled(
                    participant_id=self._participant_id, change=state.proposal, now=now
                )
            else:
                self._remaining.approve(
                    participant_id=self._participant_id, change=state.proposal, now=now
                )
        except (RemainingStudyError, PlanItemAlreadyChangedError):
            if state.scheduled:
                self._clear_choices("adjustment")
                st.session_state.pop(self._prefix + "adjustment", None)
                self._reply(
                    "計画や空き時間が変わったので、もう一度、予定名と希望の日時を教えてね。",
                    None,
                )
            else:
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
        if isinstance(state.proposal, ScheduledPlanChange):
            item = state.proposal.replacement
            task = format_plan_item_work(item=item, target=state.proposal.target)
            reply = f"「{task}」を{self._when(item)}に変更したよ。"
            if state.proposal.additional_moves:
                reply += f" 教材の順番を守るため、関連する{len(state.proposal.additional_moves)}件の予定も調整したよ。"
            self._reply(reply, None)
        else:
            self._reply("選んだ日程に残りを反映したよ。学習計画で確認できるよ。", None)

    @staticmethod
    def _when(item: PlanItem) -> str:
        day = study_date(item).strftime("%m/%d")
        if item.start_at is not None:
            day += f" {format_time(item.start_at)}〜{format_time(item.end_at)}"
        return f"{day}（{item.planned_minutes}分）"
