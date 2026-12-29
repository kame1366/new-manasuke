from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import streamlit as st

from ai.chat_advice import request_advice
from ai.reflection_models import (
    REFLECTION_INSTRUCTIONS,
    ReflectionReply,
    validate_reflection,
)
from config import ChatLimits
from domain.models import ReflectionSession
from domain.time_rules import to_jst
from repositories.reflection_repository import ReflectionRepository
from repositories.study_result_repository import StudyResultRepository
from services.reflection_facts import Fact, collect_facts
from services.reflection_memory import (
    MemoryContext,
    PendingMemory,
    ReflectionMemory,
    minimized_answer,
    reflection_memory_context,
    save_proposal,
)
from ui.chat_companion import ChatChoices, _state_prefix
from ui.chat_scope import OUTSIDE, normalize

logger = logging.getLogger(__name__)
START = "振り返る"
STOP = "終了する"
_STOP_LABELS = {STOP, "振り返りを終了したい", "振り返りを終わりたい", "振り返りを終える", "振り返りを終了"}
SKIP = "今は振り返らない"
MORE = "もう少し振り返る"
NEW_DAY = "今日の振り返りを始める"
RETRY = "再試行"
ADJUST = "予定の調整を相談する"
MAX_DEEPER = 3
INITIAL_QUESTION = "今日の勉強で、気づいたことはあった？"
FALLBACK = "簡易モードで振り返っています。"
THANKS = "話してくれてありがとう。今日もお疲れ様。"


@dataclass(frozen=True)
class ReflectionVisual:
    session_id: str
    day: date
    keys: tuple[str, ...]
    sticker: str
    proposal: PendingMemory | None


def session(owner: str) -> ReflectionSession | None:
    return st.session_state.get(_state_prefix(owner) + "reflecting")


def _label(text: str) -> str:
    return normalize(text).lstrip("/").rstrip("。!? ")


def is_start(text: str) -> bool:
    label = _label(text)
    return label in {START, NEW_DAY} or bool(re.fullmatch(
        r"(?:今日(?:の(?:勉強|学習))?を)?振り返(?:りたい|りをしたい)(?:です)?", label
    ))


def waiting(owner: str) -> bool:
    state = session(owner)
    return state is not None and state.phase in {"waiting_answer", "optional_deeper"}


def controls(text: str) -> bool:
    return is_start(text) or _label(text) in _STOP_LABELS | {SKIP, MORE, RETRY, ADJUST}


def day_label(day: date, today: date) -> str:
    if day == today:
        return "今日の振り返り"
    if day == today - timedelta(days=1):
        return "昨日の振り返り"
    return f"{day:%m/%d}の振り返り"


class ReflectionConversation:
    def __init__(self, path: Path, owner: str, now: datetime, limits: ChatLimits | None,
                 reply: Callable[..., None]) -> None:
        self.path = path
        self.owner = owner
        self.now = now
        self.today = to_jst(now).date()
        self.limits = limits
        self.reply = reply
        self.prefix = _state_prefix(owner)
        self.repository = ReflectionRepository(path)

    def handle(self, text: str, *, entry: str, pending: bool) -> None:
        state = session(self.owner)
        label = _label(text)
        if is_start(text):
            if pending:
                self.reply("確認待ちの操作があるよ。先に確認するか閉じてね。", None)
                return
            if state and (state.day == self.today or label != NEW_DAY):
                return
            if entry == "offer" and st.session_state.get(self.prefix + "reflection_offer_day") != self.today:
                return
            try:
                StudyResultRepository(self.path).suppress_reflection_offer(participant_id=self.owner, day=self.today)
            except sqlite3.Error:
                logger.warning("Could not suppress the daily reflection offer")
            st.session_state.pop(self.prefix + "reflection_choices", None)
            state = ReflectionSession(uuid4().hex, self.today, self.owner, entry, self.now)
            self._set(state)
            self._turn(state, "start")
        elif label in _STOP_LABELS | {SKIP, ADJUST}:
            if state or label == SKIP:
                self.close()
                if label == ADJUST:
                    self.reply("どの予定をいつに動かしたい？", None)
                else:
                    self.reply("了解。今日もお疲れ様。", None)
        elif state and not pending and label == MORE and state.phase == "responded" and state.depth < MAX_DEEPER:
            self._turn(replace(state, depth=state.depth + 1), "deeper")
        elif state and not pending and label == RETRY and state.retry:
            self._turn(state, *state.retry)

    def answer(self, text: str) -> None:
        state = session(self.owner)
        if not state or not waiting(self.owner):
            return
        if re.search(r"死にたい|自殺したい|消えてしまいたい|自傷したい|殺されそう", text):
            self.close()
            self.reply("あなたの安全を優先してね。話せる大人や身近な人に、今のことを伝えてね。"
                       "今すぐ危険があるなら、近くの人や緊急窓口に助けを求めてね。", None)
            return
        if _label(text) in {"特にない", "なし", "ない", "何も思いつかない", "答えたくない", "保存せず終了"}:
            self.close()
            self.reply("了解。今日もお疲れ様。", None)
            return
        self._turn(state, "answer", text)

    def close(self) -> None:
        for suffix in ("reflecting", "reflection_choices", "reflection_offer_day"):
            st.session_state.pop(self.prefix + suffix, None)

    def _set(self, state: ReflectionSession) -> None:
        st.session_state[self.prefix + "reflecting"] = state

    def _turn(self, state: ReflectionSession, phase: str, answer: str = "") -> None:
        version = state.version + 1
        self._set(replace(state, version=version, retry=None))
        try:
            facts = collect_facts(self.path, self.owner, state.day, self.now)
        except (sqlite3.Error, ValueError):
            logger.warning("Could not assemble reflection facts")
            facts = ()
        # Only the current answer and a short topic are sent with verified facts.
        safe_answer = minimized_answer(answer)
        contextual_targets = {fact.target_id for fact in facts if fact.target_id is not None}
        memory_context = reflection_memory_context(self.path, self.owner, state.day, contextual_targets)
        topic_allowed = state.topic_revision is None or (
            memory_context.enabled and state.topic_revision == memory_context.revision
        )
        payload = {"date": state.day.isoformat(), "entry": state.entry, "phase": phase,
                   "facts": [fact.payload() for fact in facts], "answer": safe_answer,
                   "topic": state.topic if topic_allowed else "", "memory": memory_context.payload()}
        limits = self.limits
        if limits is not None:
            def fits() -> bool:
                return len(REFLECTION_INSTRUCTIONS.encode()) + len(
                    json.dumps(payload, ensure_ascii=False).encode()
                ) <= limits.body_bytes

            for optional in (payload["memory"]["recent"], payload["memory"]["insights"], payload["facts"]):
                while optional and not fits():
                    optional.pop()
        offered = {row["fact_id"] for row in payload["facts"]}
        related = {row["id"] for row in payload["memory"]["insights"]}
        memory_context = replace(memory_context, insights=tuple(item for item in memory_context.insights
                                                                 if item.key in related))
        response = request_advice(
            db_path=self.path, participant_id=self.owner, submission_id=f"{state.id}:{version}",
            question=safe_answer, facts={}, limits=self.limits, reflection=payload,
            validate=lambda value: validate_reflection(value, offered, phase, safe_answer),
        ) if safe_answer or not answer else None
        state = replace(state, version=version, retry=None)
        active = session(self.owner)
        if active is None or active.id != state.id or active.version != version:
            return
        if isinstance(response, ReflectionReply) and memory_context.enabled:
            try:
                consent_is_current = ReflectionMemory(self.path, self.owner).preference() == (True, memory_context.revision)
            except sqlite3.Error:
                consent_is_current = False
            if not consent_is_current:
                response = None
        if isinstance(response, ReflectionReply):
            self._show_response(state, phase, response, facts, memory_context, safe_answer)
        else:
            self._fallback(state, phase, answer, facts, response)

    def _show_response(self, state: ReflectionSession, phase: str, response: ReflectionReply,
                       facts: tuple[Fact, ...], memory_context: MemoryContext, answer: str) -> None:
        if response.next_action in {"outside", "support"}:
            self.close()
            self.reply(OUTSIDE if response.next_action == "outside" else
                       "今は勉強よりも、あなたの安全を優先してね。話せる大人や身近な人に、今のことを伝えてね。"
                       "今すぐ危険があるなら、近くの人や緊急窓口に助けを求めてね。", None)
            return
        cards = tuple(dict.fromkeys([response.selected_fact_id, *response.card_fact_ids]))
        visible_facts = {fact.fact_id for fact in facts if fact.kind != "context"}
        cards = tuple(key for key in cards if key is not None and key in visible_facts)[:3]
        if phase == "start" and not cards:
            cards = self._default_cards(facts)
        topic = response.question or response.reply_text
        next_topic = topic
        buttons = ()
        proposal = None
        if phase == "answer" and response.memory is not None:
            saved, proposal = save_proposal(self.path, state, memory_context, response.memory, facts, answer, self.now)
            if saved:
                topic += "\n\n勉強の工夫を保存したよ。過去の記録から確認・修正できるよ。"
        if response.next_action == "adjustment" and phase == "answer":
            buttons = (ADJUST,)
        elif phase == "answer" and state.depth < MAX_DEEPER and response.next_action == "deeper":
            buttons = (MORE,)
        if response.question is not None and phase == "answer":
            topic = f"{response.reply_text}\n\n{response.question}"
        topic_revision = memory_context.revision if memory_context.enabled else None
        state = replace(state, topic=next_topic[:250], topic_revision=topic_revision,
                        phase=("optional_deeper" if phase == "deeper" else
                               "waiting_answer" if response.question else "responded"))
        self._publish(state, topic, cards, buttons, response.sticker, proposal=proposal)

    def _fallback(self, state: ReflectionSession, phase: str, answer: str,
                  facts: tuple[Fact, ...], failure: object) -> None:
        label = day_label(state.day, self.today)
        if phase == "start":
            topic = INITIAL_QUESTION if self._default_cards(facts) else "今日はどんな学習があった？"
            if state.day != self.today:
                topic = f"{label}です。勉強で気づいたことはあった？"
        elif phase == "deeper":
            topic = "次の勉強でも試してみたいことはある？"
        else:
            topic = THANKS
        retry = (phase, answer)
        limit_notice = failure if isinstance(failure, str) and "上限に達" in failure else None
        text = f"{topic}\n\n{limit_notice or FALLBACK}"
        state = replace(state, phase="responded" if phase == "answer" else "waiting_answer",
                        topic=topic, topic_revision=None, retry=retry)
        self._publish(state, text, self._default_cards(facts) if phase == "start" else (),
                      () if limit_notice else (RETRY,), "none")

    @staticmethod
    def _default_cards(facts: tuple[Fact, ...]) -> tuple[str, ...]:
        return tuple(fact.fact_id for fact in facts if fact.kind not in {"plan", "planned_time", "comparison", "context"})[:2]

    def _publish(self, state: ReflectionSession, text: str, cards: tuple[str, ...], buttons: tuple[str, ...],
                 sticker: str, *, proposal: PendingMemory | None = None) -> None:
        self._set(state)
        choices = ChatChoices("reflection", (*buttons, STOP), uuid4().hex)
        st.session_state[self.prefix + "reflection_choices"] = choices
        self.reply(text, choices, reflection=ReflectionVisual(state.id, state.day, cards, sticker, proposal))
