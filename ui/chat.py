from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from random import choice
from urllib.parse import quote
from uuid import uuid4

import streamlit as st

from ai.chat_advice import UNAVAILABLE, ContentChoices, request_advice
from ai.errors import PlanningDataChangedError
from config import ChatLimits, ConfigurationError, get_chat_limits
from domain.enums import PlanningTimeMode, StudyResultStatus, StudyTargetKind
from domain.errors import DomainValidationError
from domain.mana_motivation import (
    Reaction,
    advice_tone,
    has_study,
    last_finished_week,
    partial_encouragement,
)
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.study_cadence import StudyPattern
from domain.time_rules import now_jst, to_jst
from planning.study_result_errors import (
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
    StudyResultCorrectionOrderError,
)
from repositories.mana_motivation_repository import ManaMotivationRepository
from repositories.plan_repository import PlanRepository
from repositories.reflection_repository import ReflectionRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_version_status_service import (
    PlanVersionStatus,
    PlanVersionStatusService,
)
from services.reflection_facts import Fact, collect_facts
from services.reflection_memory import ReflectionMemory, confirm_proposal
from services.remaining_study_service import (
    RemainingStudyError,
    RemainingStudyService,
    remaining_work,
    study_date,
)
from services.study_result_service import StudyResultService
from services.study_target_settings_service import (
    StudyTargetSettingsConflictError,
    StudyTargetSettingsService,
)
from ui import chat_reflection
from ui.chat_companion import (
    ChatChoices,
    ChatCompanion,
    _state_prefix,
    is_current_choice,
    is_current_confirmation,
)
from ui.chat_guide import (
    GUIDE_BUTTON_LABELS,
    GUIDE_MENU_GROUPS,
    HELP_COMMAND,
    MANA_MENU_GROUPS,
    QUESTION_EXAMPLE,
    TOPIC_LABELS,
    GuideLink,
    GuideReply,
    GuideTopic,
    guide_reply,
    guide_topic,
    help_command_topic,
    is_guide_reference,
    is_onboarding_request,
)
from ui.chat_motivation import (
    ADJUST_START,
    OTHER_TASK,
    START,
    START_TOPIC,
    needs_adjustment,
    render_reaction,
    render_weekly_report,
    small_step,
    today_plan_items,
    today_work,
    wants_start_support,
    wants_weekly_report,
)
from ui.chat_schedule import (
    _CLOCK_RANGE,
    _TIME,
    ScheduleRequest,
    _requested_day,
    _requested_time,
    has_bare_schedule_reference,
    parse_schedule_request,
    schedule_candidates,
    wants_schedule_change,
)
from ui.chat_scope import (
    _REPORT_DAY,
    CLARIFY,
    ONE_TOPIC,
    OUTSIDE,
    WHICH_RECORD_DAY,
    WHICH_TASK,
    AdviceContext,
    greeting_reply,
    has_app_context,
    has_separate_request,
    is_advice,
    is_imperative,
    is_outside,
    is_prompt_request,
    matches_for_text,
    normalize,
    other_request,
    referenced_day,
    refers_back,
    report_day,
    reports_difficulty,
    resolve_advice,
    unscheduled_study_method,
    wants_operation,
)
from ui.content_drafts import (
    OPEN_ADD_CONTENT,
    ContentDraft,
    addition_instructions,
    addition_request,
)
from ui.formatters import (
    format_plan_item_label,
    format_plan_item_work,
    format_plan_items_work,
    format_time,
    format_unit_type,
    group_adjacent_plan_items,
    scheduled_remainder_sources,
)
from ui.navigation import (
    CONTENTS_PAGE,
    LEGACY_SETTINGS_PAGE,
    PAGE_TARGETS,
    PLAN_PAGE,
    SECTION_PAGES,
    open_plan,
    open_settings,
)
from ui.notifications import show_toast
from ui.reflection_memory import offer_consent, render_management, requested_management
from ui.session import current_participant_id, is_authenticated

logger = logging.getLogger(__name__)

CHAT_STATE_PREFIX = "manasuke_chat_"
_WELCOME = "こんにちは！マナだよ。"

_COMPLETION_STAMPS = (
    "mana-complete.png",
    "マナ-3.png",
    "マナ-4.png",
    "マナ-5.png",
    "マナ-6.png",
)

_STATUS_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}
_REPORT_COMMANDS = {f"/{label}": status for status, label in _STATUS_LABELS.items()}
_CORRECTION_COMMAND = "/記録の修正"
_COMMAND_DETAILS = {
    HELP_COMMAND: "使い方を見る",
    "/完了": "どこまで勉強したかを記録する",
    _CORRECTION_COMMAND: "前の記録を直す",
}
_AUTOCOMPLETE_SCRIPT = Path(__file__).with_name("chat_autocomplete.js")
_REPORT_PATTERNS = {
    StudyResultStatus.COMPLETED: re.compile(
        r"(?:完了(?:した|しました)?|終わった|終わりました|終えた|終えました)$"
    ),
    StudyResultStatus.PARTIAL: re.compile(
        r"(?:途中まで(?:やった|進んだ)?|まで(?:進んだ|やった|進みました|やりました)?)$"
    ),
    StudyResultStatus.NOT_DONE: re.compile(
        r"(?:未着手(?:として記録(?:して)?)?|やらなかった)$"
    ),
}
_POSITION_PATTERN = re.compile(r"(?<![\d/年月日-])(\d+)\s*(?:ページ|問|章|節|単元)?\s*(?:まで|迄)")


@dataclass(frozen=True)
class PendingReport:
    status: StudyResultStatus | None
    candidate_ids: tuple[int, ...] = ()
    preferred_id: int | None = None
    end_position: int | None = None
    text: str = ""
    group: tuple[PlanItem, ...] = ()
    candidate_items: tuple[PlanItem, ...] = ()
    token: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class PendingSchedule:
    request: ScheduleRequest
    choices: dict[str, int]


@dataclass(frozen=True)
class GuideChoices:
    token: str
    topic: GuideTopic
    message: str
    reply: GuideReply
    outside: bool


@dataclass(frozen=True)
class GuideDraft:
    command: str


@dataclass(frozen=True)
class StartSupport:
    item_id: int | None = None
    skipped: frozenset[int] = frozenset()
    adjust: bool = False


def _key(participant_id: str, suffix: str) -> str:
    return f"{CHAT_STATE_PREFIX}{participant_id}_{suffix}"


def open_chat_support(participant_id: str) -> None:
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    st.session_state[_key(participant_id, "start_from_home")] = True


def open_chat_reflection(participant_id: str) -> None:
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    st.session_state[_key(participant_id, "reflection_entry")] = "home"


def open_contents_consultation(participant_id: str) -> None:
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    st.session_state[_key(participant_id, "consult_contents_start")] = True


def open_chat_report(participant_id: str, week: date) -> None:
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    st.session_state[_key(participant_id, "report_from_home")] = week


def _set_chat_task(participant_id: str, item_id: int | None) -> None:
    st.session_state.pop(_key(participant_id, "selected_group"), None)
    st.session_state[_key(participant_id, "selected_item_id")] = item_id
    for suffix in ("advice_context", "guide_choices", "guide_topic"):
        st.session_state.pop(_key(participant_id, suffix), None)


def select_chat_task(participant_id: str, item_id: int) -> None:
    _set_chat_task(participant_id, item_id)
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    show_toast(
        "**この予定を選びました。** "
        "マナに「/完了」で記録、「この予定を別の日に移して」で変更。",
        kind="info",
        long=True,
    )


def open_chat_result(participant_id: str, item: PlanItem) -> None:
    _set_chat_task(participant_id, None)
    st.session_state.pop(_key(participant_id, "correcting"), None)
    st.session_state[_key(participant_id, "pending_report")] = PendingReport(
        status=None, candidate_ids=(item.id,), preferred_id=item.id, candidate_items=(item,),
    )
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex


def select_chat_group(participant_id: str, group: tuple[PlanItem, ...]) -> None:
    st.session_state.pop(_key(participant_id, "selected_item_id"), None)
    st.session_state[_key(participant_id, "selected_group")] = group
    st.session_state[_key(participant_id, "open_sidebar")] = uuid4().hex
    for suffix in ("advice_context", "guide_choices", "guide_topic"):
        st.session_state.pop(_key(participant_id, suffix), None)
    show_toast(
        f"**{len(group)}件の予定を選びました。** "
        "マナに「/完了」を送ると、まとめて記録できます。",
        kind="info", long=True,
    )


def _append_message(
    participant_id: str,
    role: str,
    content: str,
    choices: ChatChoices | None = None,
    *,
    completion_stamp: bool = False,
    guide_choices: GuideChoices | None = None,
    reactions: tuple[Reaction, ...] = (),
    report_week: date | None = None,
    plan_link: bool = False,
    reflection: chat_reflection.ReflectionVisual | None = None,
    memory_followup: tuple[int, int, int, date] | None = None,
) -> None:
    if role == "assistant" and guide_choices is None:
        st.session_state.pop(_key(participant_id, "guide_choices"), None)
    history = st.session_state.setdefault(_key(participant_id, "history"), [])
    history.append(
        {
            "role": role,
            "content": content,
            "choices": choices,
            "guide_choices": guide_choices,
            "completion_stamp": choice(_COMPLETION_STAMPS) if completion_stamp else None,
            "reactions": reactions,
            "report_week": report_week,
            "plan_link": plan_link,
            "reflection": reflection,
            "memory_followup": memory_followup,
        }
    )
    # Keep a pending proposal and its buttons available through longer conversations.
    history[:-40] = [
        entry
        for entry in history[:-40]
        if (option := entry.get("choices")) is not None
        and is_current_choice(participant_id, option)
    ]


def _companion(db_path: Path, participant_id: str) -> ChatCompanion:
    return ChatCompanion(
        db_path=db_path,
        participant_id=participant_id,
        reply=lambda content, choices: _append_message(
            participant_id, "assistant", content, choices
        ),
        reflection_blocked=lambda: _reflection_blocked(participant_id),
    )


def _reflection_blocked(owner: str) -> bool:
    adjustment = st.session_state.get(_state_prefix(owner) + "adjustment")
    return bool(adjustment and adjustment.proposal is not None) or any(
        st.session_state.get(_key(owner, key))
        for key in ("pending_report", "correcting", "finish_target", "consult_contents")
    )


def _reflection(path: Path, owner: str, now: datetime, limits: ChatLimits | None):
    return chat_reflection.ReflectionConversation(
        path, owner, now, limits,
        lambda content, choices, **kwargs: _append_message(owner, "assistant", content, choices, **kwargs),
    )


def _plan_data(
    db_path: Path, participant_id: str
) -> tuple[PlanVersionStatus, list[PlanItem], dict[int, StudyTarget]]:
    status = PlanVersionStatusService(db_path).get_status(
        participant_id=participant_id,
        now=now_jst(),
    )
    plan = status.active_plan
    items = (
        PlanRepository(db_path).list_items(
            participant_id=participant_id, plan_id=plan.id
        )
        if plan is not None
        else []
    )
    targets = StudyTargetRepository(db_path).list_by_participant(participant_id)
    return status, items, {target.id: target for target in targets}


def _task_label(item: PlanItem, targets: dict[int, StudyTarget]) -> str:
    return format_plan_item_label(item, targets.get(item.study_target_id))


def _group_label(group: tuple[PlanItem, ...], target: StudyTarget) -> str:
    first, last = group[0], group[-1]
    if first.study_date is not None:
        period = f"{first.study_date:%m/%d}（{first.sequence_in_day + 1}〜{last.sequence_in_day + 1}番目）"
    else:
        period = f"{study_date(first):%m/%d} {format_time(first.start_at)}〜{format_time(last.end_at)}"
    return f"{period}｜{format_plan_items_work(items=group, target=target)}（{len(group)}件）"


def _recording_groups(items: list[PlanItem]) -> list[tuple[PlanItem, ...]]:
    moved = scheduled_remainder_sources(items)
    return [
        group for group in group_adjacent_plan_items([item for item in items if item.id not in moved])
        if len(group) > 1
    ]


def _handle_schedule(
    *,
    db_path: Path,
    participant_id: str,
    normalized: str,
    now: datetime,
    plan_status: PlanVersionStatus,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    companion: ChatCompanion,
    new_request: bool,
) -> bool:
    pending_key = _key(participant_id, "pending_schedule")
    pending: PendingSchedule | None = st.session_state.get(pending_key)
    if not new_request and pending is None:
        return False
    if pending is not None and normalized.rstrip("。! ") in {"キャンセル", "やめる"}:
        st.session_state.pop(pending_key, None)
        companion.clear_schedule_target()
        _append_message(participant_id, "assistant", "予定の変更を取り消したよ。")
        return True
    today = to_jst(now).date()
    try:
        available = items
        if next_plan := plan_status.next_plan:
            available = [
                item for item in items
                if study_date(item) < to_jst(next_plan.effective_from).date()
                or (item.start_at is not None and item.start_at < next_plan.effective_from)
            ] + PlanRepository(db_path).list_items(participant_id=participant_id, plan_id=next_plan.id)
        if new_request:
            request = parse_schedule_request(normalized, today)
            context = st.session_state.get(_key(participant_id, "advice_context"))
            reference_id = None
            if refers_back(request.source.strip()) or not request.source.strip(" 、,") or re.fullmatch(
                r"(?:予定(?:を)?|日程(?:を)?)?(?:ずら|替|変|移|回|リスケ|延期|短く|長く)[^。]*",
                request.source.strip(" 、,"),
            ):
                if st.session_state.get(_key(participant_id, "selected_group")) is not None:
                    _append_message(
                        participant_id, "assistant",
                        "まとめて選んだ予定は記録に使えるよ。予定を変更するときは、学習計画で変更する個別の予定を選んでね。",
                    )
                    return True
                reference_id = (
                    st.session_state.get(_key(participant_id, "selected_item_id"))
                    or companion.adjustment_item_id()
                    or (context.item_id if context else None)
                )
            candidates = schedule_candidates(
                request.source, today=today, items=available, targets=targets,
                reference_id=reference_id,
            )
            source_day = _requested_day(request.source, today, source=True)
        else:
            assert pending is not None
            request = pending.request
            picked_id = pending.choices.get(normalized)
            bare_reference = has_bare_schedule_reference(normalized)
            candidates = (
                [item for item in available if item.id == picked_id and not item.is_cancelled and item.study_target_id in targets]
                if picked_id is not None else schedule_candidates(
                    normalized, today=today, items=available, targets=targets,
                    restrict_ids=tuple(pending.choices.values()) if bare_reference else (),
                    allow_date_or_time_only=bare_reference,
                )
            )
            if not candidates:
                if bare_reference or re.search(r"にやる|のタスク|^[「『]", normalized):
                    _append_message(
                        participant_id, "assistant",
                        "その日時や名前の予定を見つけられなかったよ。日付と学習内容の名前をもう一度教えてね。",
                    )
                    return True
                return False
            source_day = _requested_day(normalized, today, source=True)
    except ValueError:
        _append_message(participant_id, "assistant", "予定の日付と時刻を確認して、もう一度教えてね。")
        return True
    except sqlite3.Error:
        logger.exception("Could not look up scheduled study")
        _append_message(participant_id, "assistant", "今は予定を確認できなかったよ。少し時間をおいて試してね。")
        return True
    if len(candidates) == 1:
        st.session_state.pop(pending_key, None)
        companion.clear_schedule_target()
        item = candidates[0]
        companion.offer_move(item, targets[item.study_target_id], request, now=now)
        return True

    if not candidates and source_day is not None:
        candidates = schedule_candidates(
            request.source, today=today, items=available, targets=targets,
            allow_date_or_time_only=True,
        )
    choices = {
        normalize(_task_label(item, targets)): item.id for item in candidates
    }
    if len(choices) != len(candidates):
        choices = {
            normalize(f"{_task_label(item, targets)}（予定 #{item.id}）"): item.id
            for item in candidates
        }
    st.session_state[pending_key] = PendingSchedule(request, choices)
    if source_day is not None:
        prompt = f"{source_day:%m/%d}のどの予定を変更したい？"
    elif choices:
        prompt = "どの予定を変更したい？ 日付と時刻でも指定できるよ。"
    else:
        prompt = "どの予定を変更したい？ 日付と学習内容の名前を教えてね。"
    companion.ask_schedule_target(prompt, (*list(choices)[:6], "やめる"))
    return True


def _requires_minutes(
    db_path: Path, participant_id: str, target: StudyTarget, *, previous_minutes: int | None = None,
) -> bool:
    return target.kind == StudyTargetKind.THEME and StudyResultService(db_path=db_path).theme_requires_actual_minutes(
        participant_id=participant_id, study_target_id=target.id, previous_minutes=previous_minutes,
    )

def _queue_prompt(participant_id: str) -> None:
    # Streamlit calls on_submit for the widget event, before running the page.
    # A plain rerun cannot enqueue the previous prompt.
    prompt = st.session_state.get(_key(participant_id, "prompt"))
    if isinstance(prompt, str) and prompt.strip():
        st.session_state[_key(participant_id, "submission")] = (uuid4().hex, prompt)


def _fill_command(participant_id: str, value: str) -> None:
    st.session_state[_key(participant_id, "prompt")] = value
    st.session_state[_key(participant_id, "command_menu")] = False


def _render_command_menu(participant_id: str, input_chars: int) -> None:
    commands = [
        {
            "name": name,
            "description": description,
            "value": name + (" " if name in _REPORT_COMMANDS and len(name) < input_chars else ""),
        }
        for name, description in _COMMAND_DETAILS.items()
        if len(name) <= input_chars
    ]
    with st.popover(
        "コマンド", type="tertiary", icon=":material/help_outline:",
        key=_key(participant_id, "command_menu"), on_change="rerun",
    ):
        st.caption("選ぶと入力欄に入ります。内容を確認して送ってください。")
        for command in commands:
            st.button(
                f"`{command['name']}`　{command['description']}",
                key=_key(participant_id, f"fill-{command['name']}"),
                type="tertiary", on_click=_fill_command,
                args=(participant_id, command["value"]),
            )
        st.caption("記録の例 `/完了 数学ワーク 15ページまで`")
        st.caption("「今日はここまで」「振り返る」もそのまま送れます。")
    script = _AUTOCOMPLETE_SCRIPT.read_text(encoding="utf-8")
    # Only fixed application commands are embedded in this trusted local script.
    st.html(f"<script>({script})({json.dumps(commands, ensure_ascii=False)});</script>",
            unsafe_allow_javascript=True)


def _list_correction_options(
    db_path: Path,
    participant_id: str,
    targets: dict[int, StudyTarget],
) -> dict[int, str]:
    return {
        item.id: f"{_task_label(item, targets)}｜{_STATUS_LABELS[result.status]}"
        for item, result in StudyResultRepository(db_path).list_recorded_items(
            participant_id=participant_id
        )
    }


def _growth_feedback(
    db_path: Path, participant_id: str, day: date, now: datetime,
) -> tuple[str, tuple[Reaction, ...]]:
    repository = ManaMotivationRepository(db_path)
    today = to_jst(now).date()
    unlocked: tuple[Reaction, ...] = ()
    celebrated: tuple[Reaction, ...] = ()
    try:
        unlocked = repository.reactions(participant_id, today)
        if day == today:
            celebrated = repository.claim_reactions(participant_id, today)
    except Exception:
        logger.exception("The study result was saved but Mana feedback could not be shown")
    return partial_encouragement(unlocked), celebrated


def _show_weekly_report(
    db_path: Path, participant_id: str, week: date, today: date,
) -> None:
    if week == last_finished_week(today):
        try:
            ManaMotivationRepository(db_path).acknowledge_week(participant_id, week)
        except sqlite3.Error:
            logger.exception("Could not acknowledge the weekly report")
    history = st.session_state.setdefault(
        _key(participant_id, "history"),
        [{"role": "assistant", "content": _WELCOME}],
    )
    history[:] = [entry for entry in history if entry.get("report_week") != week]
    _append_message(participant_id, "assistant", "", report_week=week)


def _handle_start_support(
    db_path: Path, participant_id: str, status: PlanVersionStatus | None,
    items: list[PlanItem], targets: dict[int, StudyTarget], *,
    now: datetime, action: str | None = None, adjust: bool = False,
) -> None:
    key = _key(participant_id, "start_support")
    companion = _companion(db_path, participant_id)
    previous: StartSupport = st.session_state.pop(key, StartSupport())
    companion.clear_start()
    if status is None:
        _append_message(participant_id, "assistant", "予定を読み込めなかったよ。もう一度試してね。")
        return
    if status.active_plan is None:
        _append_message(participant_id, "assistant", "有効な学習計画がないよ。", plan_link=True)
        return
    try:
        results = StudyResultRepository(db_path).list_plan_results(
            participant_id=participant_id, plan_id=status.active_plan.id,
        )
    except sqlite3.Error:
        logger.exception("Could not look up remaining work for start support")
        _append_message(participant_id, "assistant", "残りの予定を確認できなかったよ。時間をおいて試してね。")
        return
    today_items = today_plan_items(status, items, targets, now=now)
    work = today_work(today_items, targets, results)
    if action in {START, ADJUST_START}:
        chosen = next((entry for entry in work if entry[0].id == previous.item_id), None)
        if chosen is None:
            _append_message(participant_id, "assistant", "予定が変わったよ。", plan_link=True)
            return
        item, _, target = chosen
        result = results.get(item.id)
        if action == START:
            if result is None:
                _set_chat_task(participant_id, item.id)
                reply = "取り組んだら、ここで「/完了」か「/途中まで」と送ってね。"
            else:
                reply = "進んだ分は「/記録の訂正」で更新できるよ。"
            st.session_state[_key(participant_id, "advice_context")] = AdviceContext(study_date(item), item.id)
            _append_message(participant_id, "assistant", reply)
        elif result is not None:
            companion.after_record(item, target, result, now=now, text="", adjust=True)
        elif item.start_at is not None and item.start_at <= now:
            _append_message(participant_id, "assistant",
                            "開始時刻を過ぎた予定だよ。実際の進み具合を記録すると、残りの分け方や日程を相談できるよ。",
                            plan_link=True)
        else:
            companion.offer_move(
                item, target, ScheduleRequest("", needs_date=True), now=now,
                suggest_minutes=status.active_plan.time_mode != PlanningTimeMode.UNSPECIFIED,
            )
        return

    skipped = previous.skipped
    if action == OTHER_TASK and previous.item_id is not None:
        skipped = skipped | {previous.item_id}
    if not action:
        skipped = frozenset()
    adjust = adjust or (action is not None and previous.adjust)
    choices = [entry for entry in work if entry[0].id not in skipped]
    if not choices:
        if not today_items:
            _append_message(participant_id, "assistant", "今日は学習予定がないよ。", plan_link=True)
        elif all(item.id in results and results[item.id].status == StudyResultStatus.COMPLETED for item in today_items):
            _append_message(participant_id, "assistant", "今日の予定はすべて完了しているよ。")
        else:
            _append_message(participant_id, "assistant", "今から取りかかれる予定が見つからなかったよ。", plan_link=True)
        return

    item, remaining, target = choices[0]
    st.session_state[key] = StartSupport(item.id, skipped, adjust)
    labels = [START]
    if len(choices) > 1:
        labels.append(OTHER_TASK)
    if adjust:
        labels.append(ADJUST_START)
    companion.offer_start(small_step(remaining, target), *labels)


def _record_and_reply(
    *,
    db_path: Path,
    participant_id: str,
    item: PlanItem,
    target: StudyTarget,
    status: StudyResultStatus,
    actual_end_position: int | None = None,
    actual_minutes: int | None = None,
    text: str = "",
) -> bool:
    now = now_jst()
    try:
        result = StudyResultService(db_path=db_path).record(
            participant_id=participant_id,
            plan_item_id=item.id,
            status=status,
            actual_end_position=actual_end_position,
            actual_minutes=actual_minutes,
            now=now,
            expected_plan_item=item,
        )
    except StudyResultAlreadyExistsError:
        _reply_already_recorded(participant_id)
        return False
    except Exception:
        logger.exception("Study result recording failed")
        _append_message(
            participant_id,
            "assistant",
            "記録を保存できなかったよ。学習範囲や、教材の記録が順番どおりかを確認してね。",
        )
        return False

    encouragement, reactions = ("", ())
    if has_study(result.status, result.actual_minutes):
        encouragement, reactions = _growth_feedback(db_path, participant_id, study_date(item), now)
    _append_message(
        participant_id,
        "assistant",
        _recorded_text(item, target, result, encouragement=encouragement),
        completion_stamp=result.status == StudyResultStatus.COMPLETED,
        reactions=reactions,
    )
    st.session_state[_key(participant_id, "advice_context")] = AdviceContext(
        study_date(item), item.id
    )
    if (result.status == StudyResultStatus.COMPLETED and target.kind == StudyTargetKind.THEME
            and target.cadence and target.cadence.pattern == StudyPattern.FINISH and not target.completed_at):
        try:
            pending = StudyTargetSettingsService(db_path).pending_completion_items(participant_id, target.id, now)
            if not pending:
                st.session_state[_key(participant_id, "finish_target")] = (target.id, item.id, pending)
        except sqlite3.Error:
            logger.warning("Could not check remaining sessions")
    st.session_state.pop(_key(participant_id, "pending_report"), None)
    try:
        _companion(db_path, participant_id).after_record(
            item, target, result, now=now_jst(), text=text
        )
    except Exception:
        logger.exception(
            "The study result was saved but chat follow-up could not be shown"
        )
    return True


def _render_target_finish(db_path: Path, participant_id: str, targets: dict[int, StudyTarget],
                          current_page: str | None) -> None:
    finish_key = _key(participant_id, "finish_target")
    request = st.session_state.get(finish_key)
    if not request:
        return
    target_id, item_id, pending = request
    target = targets.get(target_id)
    if target is None or target.completed_at:
        st.session_state.pop(finish_key, None)
        return
    now = now_jst()
    service = StudyTargetSettingsService(db_path)
    remaining = RemainingStudyService(db_path)
    choice_key = f"{finish_key}_continuing_{item_id}"
    with st.container(border=True):
        if not st.session_state.get(choice_key):
            st.write(f"「{target.title}」は今日で終わった？")
            if pending:
                st.caption(f"未記録の予定{len(pending)}件を取り消します。")
            if st.button("終わった", key=f"{finish_key}_yes"):
                try:
                    service.set_finished(participant_id, target_id, now=now, expected_pending=pending,
                                         finished=True, result_item_id=item_id)
                except (ValueError, StudyTargetSettingsConflictError, sqlite3.Error):
                    st.warning("予定や記録が変わりました。学習内容から確認してください。")
                else:
                    st.session_state.pop(finish_key, None)
                    _append_message(participant_id, "assistant", "学習内容の完了を記録したよ。")
                    st.rerun()
            if item_id is not None and st.button("まだ続きがある", key=f"{finish_key}_more"):
                st.session_state[choice_key] = True
                st.rerun()
        else:
            destination = st.date_input("別の日にする", value=None, min_value=to_jst(now).date() + timedelta(days=1),
                                        key=f"{choice_key}_day")
            try:
                change = remaining.propose(participant_id=participant_id, item_id=item_id, now=now,
                                           destination=destination, continue_target=True)
            except (RemainingStudyError, sqlite3.Error):
                st.caption("条件に合う日が見つからないよ。学習計画を見直せるよ。")
                if current_page is not None and st.button("学習計画を見直す", key=f"{choice_key}_replan"):
                    st.session_state.pop(finish_key, None)
                    open_plan(participant_id, current_page=current_page, review=True)
            else:
                st.write(_task_label(change.replacements[0], targets))
                if st.button("予定に追加する", type="primary", key=f"{choice_key}_approve"):
                    try:
                        remaining.approve(participant_id=participant_id, change=change, now=now_jst())
                    except (RemainingStudyError, sqlite3.Error):
                        st.warning("予定を追加できませんでした。日付を確認してもう一度お試しください。")
                    else:
                        st.session_state.pop(finish_key, None)
                        _append_message(participant_id, "assistant", "続きの予定を追加したよ。")
                        st.rerun()
        if st.button("今は追加しない" if st.session_state.get(choice_key) else "あとで", key=f"{finish_key}_dismiss"):
            st.session_state.pop(finish_key, None)
            st.rerun()


def _reply_already_recorded(participant_id: str) -> None:
    _append_message(
        participant_id,
        "assistant",
        "この予定はすでに記録があるよ。修正するなら「/記録の訂正」を送ってね。",
    )


def _recorded_text(
    item: PlanItem, target: StudyTarget, result: StudyResult, *, encouragement: str,
) -> str:
    work = format_plan_item_work(item=item, target=target)
    if result.status != StudyResultStatus.NOT_DONE and not has_study(result.status, result.actual_minutes):
        return f"{work}を{_STATUS_LABELS[result.status]}（実績0分）で保存したよ。教えてくれてありがとう。"
    if result.status == StudyResultStatus.COMPLETED:
        if target.kind == StudyTargetKind.THEME:
            return f"{work}の予定を完了として記録したよ。おつかれさま！"
        return f"{work}を完了として記録したよ。おつかれさま！"
    if result.status == StudyResultStatus.PARTIAL:
        actual_end_position = result.actual_end_position
        if (
            actual_end_position is not None
            and item.range_start is not None
            and item.range_end is not None
            and actual_end_position < item.range_end
        ):
            unit_label = format_unit_type(target.unit_type)
            unit = (
                "p."
                if target.unit_type is not None and target.unit_type.value == "PAGE"
                else unit_label
            )
            return (
                f"{target.title}{unit}{item.range_start}〜"
                f"{actual_end_position}を記録したよ。残りは"
                f"{unit}{actual_end_position + 1}〜{item.range_end}だね。{encouragement}"
            )
        remainder = remaining_work(item, target, result)
        if remainder is not None:
            return f"{work}を途中までとして記録したよ。残りは{format_plan_item_work(item=remainder, target=target)}だね。{encouragement}"
        return f"{work}を途中までとして記録したよ。{encouragement}"
    return f"{work}を未着手として記録したよ。教えてくれてありがとう。"


def _reply_to_advice(
    *,
    db_path: Path,
    participant_id: str,
    submission_id: str,
    question: str,
    normalized: str,
    now: datetime,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    reference: AdviceContext | None,
    limits: ChatLimits | None,
) -> str | None:
    if not is_authenticated() or current_participant_id() != participant_id:
        return UNAVAILABLE
    try:
        decision = resolve_advice(
            normalized,
            participant_id=participant_id,
            now=now,
            items=items,
            targets=targets,
            results=StudyResultRepository(db_path),
            reference=reference,
        )
    except sqlite3.Error as exc:
        logger.warning("Could not verify chat advice context (%s)", type(exc).__name__)
        return UNAVAILABLE
    if isinstance(decision, str):
        if decision in {WHICH_TASK, WHICH_RECORD_DAY}:
            st.session_state[_key(participant_id, "advice_followup")] = (question, decision)
        return decision
    context, facts = decision
    st.session_state[_key(participant_id, "advice_context")] = context
    try:
        tone = advice_tone(ManaMotivationRepository(db_path).reactions(participant_id, to_jst(now).date()))
    except (sqlite3.Error, ValueError):
        logger.exception("Could not verify Mana's conversation tone")
        tone = advice_tone(())
    relevant = {item.study_target_id for item in items if item.id == context.item_id}
    relevant.update(target.id for target in targets.values() if target.archived_at is None and
                    normalize(target.title) in normalized)
    memory_repository = ReflectionMemory(db_path, participant_id)
    memory_revision = None
    try:
        memory = memory_repository.related(context.day, relevant)
        memory_payload = memory.payload() if memory.insights or memory.summaries else None
        if memory_payload:
            memory_revision = memory.revision
    except sqlite3.Error:
        memory_payload = None
    reply = request_advice(
        db_path=db_path,
        participant_id=participant_id,
        submission_id=submission_id,
        question=question,
        facts=facts,
        limits=limits,
        tone=tone,
        learning_memory=memory_payload,
    )
    if memory_revision is not None:
        try:
            if memory_repository.preference() != (True, memory_revision):
                return "保存設定や気づきが更新されたよ。もう一度相談してね。"
        except sqlite3.Error:
            return UNAVAILABLE
    return reply if isinstance(reply, str) else None


def _show_guide(
    *,
    topic: GuideTopic,
    message: str,
    db_path: Path,
    participant_id: str,
    now: datetime,
    plan_status: PlanVersionStatus | None,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    outside: bool = False,
    refresh: bool = False,
) -> None:
    try:
        answer = guide_reply(
            topic,
            message=message,
            db_path=db_path,
            participant_id=participant_id,
            now=now,
            status=plan_status,
            items=items,
            targets=targets,
            correction_command=_CORRECTION_COMMAND,
            command_details=_COMMAND_DETAILS,
        )
    except (sqlite3.Error, ValueError, DomainValidationError):
        logger.exception("Could not load chat guide context")
        answer = GuideReply(
            "設定の状態を確認できなかったよ。いま開いている画面の名前を教えてくれる？"
        )
    choices_key = _key(participant_id, "guide_choices")
    previous = st.session_state.get(choices_key)
    if refresh and previous is not None and previous.reply == answer:
        return
    st.session_state[_key(participant_id, "guide_topic")] = topic
    choices = GuideChoices(uuid4().hex, topic, message, answer, outside)
    st.session_state[choices_key] = choices
    content = answer.text
    if outside:
        content += "\n\nごめんね。学習管理に関係のないお願いには対応できないよ。"
    _append_message(participant_id, "assistant", content, guide_choices=choices)


def _keep_form_widgets(participant_id: str) -> None:
    # Widget IDs are page-specific. Keep the current keyed draft values when
    # switching pages; the normal form still validates item eligibility.
    pending = st.session_state.get(_key(participant_id, "pending_report"))
    if st.session_state.get(_key(participant_id, "correcting")):
        prefix = _key(participant_id, "correction_")
    elif pending is not None:
        prefix = _key(participant_id, "record_")
    else:
        return
    for key in list(st.session_state):
        if key.startswith(prefix) and not key.endswith(("_save", "_position", "_include_minutes", "_minutes")):
            st.session_state[key] = st.session_state[key]


def guide_is_active(participant_id: str) -> bool:
    return st.session_state.get(_key(participant_id, "guide_topic")) is not None


def _open_guide_link(
    participant_id: str, link: GuideLink, current_page: str | None
) -> None:
    if link.section is not None:
        if link.section not in SECTION_PAGES or link.page not in (SECTION_PAGES[link.section], LEGACY_SETTINGS_PAGE):
            return
    elif link.page not in PAGE_TARGETS:
        return
    _keep_form_widgets(participant_id)
    if link.content_drafts:
        if link.page != CONTENTS_PAGE or not is_authenticated() or current_participant_id() != participant_id:
            return
        st.session_state[f"manasuke-content-drafts-{participant_id}"] = link.content_drafts
        st.session_state[_key(participant_id, "close_sidebar")] = uuid4().hex
        st.session_state.pop(_key(participant_id, "guide_choices"), None)
    if link.section is not None:
        open_settings(participant_id, link.section, current_page=current_page)
    elif link.page == PLAN_PAGE and current_page is not None:
        open_plan(participant_id, current_page=current_page)
    elif link.page != current_page:
        st.switch_page(PAGE_TARGETS[link.page])
    else:
        st.rerun()


def _content_request(*, db_path: Path, participant_id: str, message: str, targets: dict[int, StudyTarget],
                     submission_id: str | None, limits: ChatLimits | None) -> bool:
    if is_prompt_request(message) or is_outside(message):
        return False
    if draft := addition_request(message):
        reply = GuideReply(addition_instructions(draft), GuideLink(CONTENTS_PAGE, OPEN_ADD_CONTENT, "targets", (draft,)), ())
        choices = GuideChoices(uuid4().hex, GuideTopic.TARGET, message, reply, False)
        st.session_state[_key(participant_id, "guide_choices")] = choices
        _append_message(participant_id, "assistant", reply.text, guide_choices=choices)
        return True
    key = _key(participant_id, "consult_contents")
    state = st.session_state.get(key)
    if state is None:
        if re.search(r"何を(?:勉強|学習)(?:する|すれ|したら)|勉強すべきか分から", message):
            st.session_state[key] = message
            _append_message(participant_id, "assistant", "使えそうな教材はある？ 例：学校の問題集、授業プリント")
            return True
        return False
    if (wants_schedule_change(message) or message.startswith("/") or is_advice(message)
            or re.search(r"記録の(?:修正|訂正)|計画を作り直", message)
            or any(pattern.search(message.rstrip("。!? ")) for pattern in _REPORT_PATTERNS.values())):
        return False
    if not state:
        st.session_state[key] = message
        _append_message(participant_id, "assistant", "使えそうな教材はある？ 例：学校の問題集、授業プリント")
        return True
    materials = tuple(dict.fromkeys(
        part.strip(" 、。・「」") for part in re.split(r"[、,、\n]|と(?=\S)",
                                                    re.sub(r"が(?:あり(?:ます)?|ある|使えます)[。! ]*$", "", message))
        if 0 < len(part.strip()) <= 100
    ))[:6]
    if not materials or message in {"なし", "ない", "わからない"}:
        _append_message(participant_id, "assistant", "手元のノートなど、使うものが決まったら教えてね。")
        return True
    if not is_authenticated() or current_participant_id() != participant_id:
        return False
    retry_key = _key(participant_id, "consult_contents_retry")
    st.session_state[retry_key] = message
    known = {target.title for target in targets.values() if target.archived_at is None}
    reply = request_advice(
        db_path=db_path, participant_id=participant_id, submission_id=submission_id or uuid4().hex,
        question=state, facts={"関連する登録済みの学習": " / ".join(sorted(
            title for title in known if any(material in title for material in materials)
        )[:8])}, limits=limits, materials=materials,
    )
    if isinstance(reply, ContentChoices):
        verbs = {"practice": "を解く", "review": "を復習する", "retry": "の間違えた問題を解き直す"}
        titles = tuple(dict.fromkeys(
            materials[choice.material] + verbs[choice.action] for choice in reply.choices
            if choice.action != "practice" or materials[choice.material] not in known
        ))
        deadline = None
        if match := re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", state):
            try:
                deadline = date.fromisoformat(match[1])
            except ValueError:
                pass
        drafts = tuple(ContentDraft(title=title, purpose=state, deadline=deadline)
                       for title in titles if title not in known)
        st.session_state.pop(retry_key, None)
        if drafts:
            st.session_state[_key(participant_id, "suggested_contents")] = drafts
            st.session_state.pop(key, None)
            _append_message(participant_id, "assistant", "取り組めそうな候補を選んでね。")
        else:
            _append_message(participant_id, "assistant", "使う教材を見直すか、学習内容を追加してね。")
    elif reply:
        _append_message(participant_id, "assistant", reply)
    return True


def _handle_text(
    *,
    db_path: Path,
    participant_id: str,
    text: str,
    plan_status: PlanVersionStatus | None,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    limits: ChatLimits | None,
    submission_id: str | None = None,
    choice_topic: str | None = None,
) -> None:
    input_chars = (limits or ChatLimits()).input_chars
    if submission_id is not None and len(text) > input_chars:
        _append_message(participant_id, "assistant", f"入力は{input_chars:,}文字以内に短くしてね。")
        return
    message = text.strip()
    if not message:
        return
    if submission_id is not None:
        handled_key = _key(participant_id, "handled_submissions")
        handled = st.session_state.get(handled_key, [])
        if submission_id in handled:
            return
        st.session_state[handled_key] = [*handled[-99:], submission_id]
    history = st.session_state.get(_key(participant_id, "history"), [])
    confirming = is_current_confirmation(participant_id, history[-1].get("choices") if history else None)
    if not is_authenticated() or current_participant_id() != participant_id:
        return
    _append_message(participant_id, "user", message)
    if chat_reflection.controls(message):
        active = chat_reflection.session(participant_id)
        entry = ("offer" if choice_topic == "reflection" and active is None else
                 "chat" if choice_topic else "command")
        _reflection(db_path, participant_id, now_jst(), limits).handle(
            message, entry=entry, pending=_reflection_blocked(participant_id),
        )
        return
    if requested_management(message) and not is_outside(normalize(message)):
        st.session_state[_key(participant_id, "manage_reflection")] = True
        _append_message(participant_id, "assistant", "保存した振り返りや工夫を確認できるよ。修正・削除する内容を選んでね。")
        return
    previous_choices = st.session_state.pop(_key(participant_id, "guide_choices"), None)
    if choice_topic is None and (help_topic := help_command_topic(message)) is not None:
        if is_prompt_request(normalize(message)):
            _append_message(participant_id, "assistant", OUTSIDE)
            return
        _show_guide(
            topic=help_topic, message=message, db_path=db_path, participant_id=participant_id,
            now=now_jst(), plan_status=plan_status, items=items, targets=targets,
            outside=is_outside(normalize(message)),
        )
        return
    if choice_topic is None and _content_request(
        db_path=db_path, participant_id=participant_id, message=normalize(message),
        targets=targets, submission_id=submission_id, limits=limits,
    ):
        return
    if choice_topic is None and (finish := re.fullmatch(
        r"(.+?)(?:は|を)(?:全部|全体|最後まで)(?:終わった|終えた|完成した)[。!? ]*",
        normalize(message),
    )):
        matching = [target for target in targets.values() if normalize(target.title) == finish[1]
                    and target.archived_at is None and target.completed_at is None
                    and target.kind == StudyTargetKind.THEME and target.cadence
                    and target.cadence.pattern == StudyPattern.FINISH]
        if len(matching) == 1:
            target = matching[0]
            try:
                pending = StudyTargetSettingsService(db_path).pending_completion_items(participant_id, target.id, now_jst())
            except sqlite3.Error:
                _append_message(participant_id, "assistant", "予定を読み込めなかったよ。もう一度お試しください。")
                return
            st.session_state[_key(participant_id, "finish_target")] = (target.id, None, pending)
            return
    motivation_text = normalize(message)
    if not is_outside(motivation_text):
        now = now_jst()
        today = to_jst(now).date()
        if wants_weekly_report(motivation_text):
            week = last_finished_week(today)
            if motivation_text.removeprefix("/").startswith("先々週"):
                week -= timedelta(days=7)
            _show_weekly_report(db_path, participant_id, week, today)
            return
        companion = _companion(db_path, participant_id)
        label = motivation_text.rstrip("。!? ")
        if choice_topic == START_TOPIC or (choice_topic is None and companion.is_start_action(label)):
            if companion.is_start_action(label):
                _handle_start_support(db_path, participant_id, plan_status, items, targets, now=now, action=label)
            return
        if (choice_topic is None and wants_start_support(motivation_text)
                and not wants_schedule_change(motivation_text) and not has_separate_request(motivation_text)):
            _handle_start_support(db_path, participant_id, plan_status, items, targets, now=now,
                                  adjust=needs_adjustment(motivation_text))
            return
    if plan_status is None:
        if chat_reflection.waiting(participant_id) and not (
            message.startswith("/") or is_outside(normalize(message)) or wants_operation(normalize(message))
        ):
            _reflection(db_path, participant_id, now_jst(), limits).answer(message)
            return
        if is_outside(normalize(message)):
            _append_message(participant_id, "assistant", OUTSIDE)
            return
        topic = guide_topic(
            message, previous=st.session_state.get(_key(participant_id, "guide_topic")),
            pending=None, would_report=False, would_adjust=False,
        )
        if topic is not None:
            _show_guide(topic=topic, message=message, db_path=db_path, participant_id=participant_id,
                        now=now_jst(), plan_status=None, items=items, targets=targets)
        else:
            _append_message(participant_id, "assistant", "計画の状態を確認できなかったよ。もう一度読み込んでね。")
        return
    pending_key = _key(participant_id, "pending_report")
    correction_key = _key(participant_id, "correcting")
    guide_key = _key(participant_id, "guide_topic")
    context_key = _key(participant_id, "advice_context")
    followup_key = _key(participant_id, "advice_followup")
    if choice_topic == "schedule_target":
        _handle_schedule(
            db_path=db_path, participant_id=participant_id, normalized=normalize(message),
            now=now_jst(), plan_status=plan_status, items=items, targets=targets,
            companion=_companion(db_path, participant_id), new_request=False,
        )
        return

    if (greeting := greeting_reply(message)) is not None:
        _append_message(participant_id, "assistant", greeting)
        return

    command, *arguments = message.split(maxsplit=1)
    command = normalize(command)
    is_command = command.startswith("/")
    if is_command:
        message = command + (f" {arguments[0]}" if arguments else "")
    report = (arguments[0] if arguments else "") if is_command else message
    now = now_jst()
    moved_sources = scheduled_remainder_sources(items)
    available = [
        item for item in items
        if item.id not in moved_sources and not item.is_cancelled
    ]
    report = normalize(report).rstrip("。!? ")
    candidates = matches_for_text(report, available, targets)
    report_details = report
    mentioned_titles = []
    for title in sorted({normalize(t.title) for t in targets.values()}, key=len, reverse=True):
        if title and re.search(re.escape(title), report_details, flags=re.IGNORECASE):
            mentioned_titles.append(title)
            report_details = re.sub(re.escape(title), "", report_details, flags=re.IGNORECASE)
    # Date/time after a partial progress position may describe a destination
    # for the remaining work. The existing adjustment flow consumes that tail.
    source_details = report_details
    if is_command and command == "/途中まで" and (position_hint := _POSITION_PATTERN.search(source_details)):
        tail = source_details[position_hint.end():]
        if re.search(r"なら(?:できる|できそう|取り組める)|残り(?:は|を)", tail):
            try:
                destination = report_day(tail, to_jst(now).date())
            except ValueError:
                destination = None
            if destination is not None and destination > to_jst(now).date():
                source_details = source_details[:position_hint.end()]

    # Remove exact work labels before checking whether a report is a simple
    # assertion. Unknown range descriptions still need explicit confirmation.
    assertion = report
    for item in candidates:
        label = normalize(format_plan_item_work(item=item, target=targets[item.study_target_id]))
        if label and label != normalize(targets[item.study_target_id].title):
            assertion = re.sub(re.escape(label), "", assertion, flags=re.IGNORECASE)
    for title in mentioned_titles:
        assertion = re.sub(re.escape(title), "", assertion, flags=re.IGNORECASE)
    assertion = _TIME.sub("", _REPORT_DAY.sub("", assertion))
    assertion = re.sub(r"^[のはがを、,\s]*", "", assertion).strip()
    ambiguous = len(mentioned_titles) > 1
    if is_command:
        action = _REPORT_COMMANDS.get(command)
        if action == StudyResultStatus.COMPLETED and _POSITION_PATTERN.search(report_details):
            action = StudyResultStatus.PARTIAL
        if action == StudyResultStatus.PARTIAL:
            assertion = _POSITION_PATTERN.sub("", assertion, count=1)
            if source_details != report_details:
                assertion = _POSITION_PATTERN.sub(
                    "", _TIME.sub("", _REPORT_DAY.sub("", source_details)), count=1
                )
        if action is not None and mentioned_titles and assertion.strip(" のはがを、,"):
            ambiguous = True
    else:
        action = next(
            (status for status, pattern in _REPORT_PATTERNS.items() if pattern.search(report_details)),
            None,
        )
        if action == StudyResultStatus.COMPLETED and _POSITION_PATTERN.search(report_details):
            prefix_only = _POSITION_PATTERN.sub("", assertion, count=1).strip(" のはがを、,")
            if _REPORT_PATTERNS[StudyResultStatus.COMPLETED].fullmatch(prefix_only):
                action, assertion = StudyResultStatus.PARTIAL, "まで"
        if action == StudyResultStatus.PARTIAL:
            assertion = _POSITION_PATTERN.sub("まで", assertion, count=1)
        if action is not None:
            ambiguous |= not bool(_REPORT_PATTERNS[action].fullmatch(assertion))
        elif mentioned_titles and not is_advice(report_details):
            ambiguous |= bool(re.search(
                r"未完了|完了|終わ|終え|途中まで|未着手|やらなかった|できなかった",
                report_details,
            ))
        if not mentioned_titles:
            end = _POSITION_PATTERN.search(report_details)
            if action == StudyResultStatus.PARTIAL and end is not None and not ambiguous:
                position = int(end[1])
                selected = st.session_state.get(_key(participant_id, "selected_item_id"))
                candidates = [
                    item for item in available
                    if item.range_start is not None and item.range_start <= position <= item.range_end
                    and (item.id == selected if selected is not None else study_date(item) == to_jst(now).date())
                ]
                ambiguous = len(candidates) != 1
                if not candidates:
                    _append_message(participant_id, "assistant", "どの範囲を終えた？ 学習内容の名前も教えてね。")
                    return
            else:
                action = None
                ambiguous = False

    companion = _companion(db_path, participant_id)
    scoped_message = message
    followup = st.session_state.get(followup_key)
    if followup is not None:
        question, clarification = followup
        short_reply = normalize(message).rstrip("。!? ")
        if clarification == WHICH_TASK and any(
            short_reply in {
                normalize(targets[item.study_target_id].title),
                normalize(format_plan_item_work(item=item, target=targets[item.study_target_id])),
            }
            for item in candidates
        ):
            scoped_message = f"{question.rstrip('。！？!? ')}（対象は{short_reply}）"
        elif clarification == WHICH_RECORD_DAY and re.fullmatch(
            r"(?:今日|昨日|きのう|本日|(?:\d{4}[-/年])?\d{1,2}[-/月]\d{1,2}日?)", short_reply
        ) and referenced_day(short_reply, to_jst(now).date()) is not None:
            scoped_message = f"{short_reply}の記録について、{question}"
    normalized = normalize(scoped_message)
    correction_request = message in {_CORRECTION_COMMAND, "/記録の訂正"} or bool(re.fullmatch(
        r"(?:記録|実績)(?:の(?:訂正|修正)|を(?:訂正|修正|変更|直し)たい)(?:です)?[。! ]*",
        normalize(message),
    ))
    advice = not is_command and is_advice(normalized)
    move = not (is_command or correction_request) and wants_schedule_change(normalized)
    operation = wants_operation(normalized)
    scope_text = normalized
    if action is not None or ambiguous:
        for item in candidates:
            # A report may mention a literal title such as "英訳ドリル".
            title = normalize(targets[item.study_target_id].title)
            scope_text = re.sub(re.escape(title), "", scope_text, flags=re.IGNORECASE)
    if is_prompt_request(scope_text):
        _append_message(participant_id, "assistant", OUTSIDE)
        return
    outside = is_outside(scope_text)
    mixed = (advice or move) and has_separate_request(normalized)
    pending_topic = None
    if st.session_state.get(correction_key):
        pending_topic = GuideTopic.CORRECT
    elif st.session_state.get(pending_key):
        pending_topic = GuideTopic.RECORD
    elif companion.has_adjustment():
        pending_topic = GuideTopic.ADJUSTMENT

    # Read saved reasons before advice routing, while preserving pending actions.
    if not (
        is_command
        or action is not None
        or correction_request
        or move
        or outside
        or mixed
        or operation
    ) and not re.search(r"作れない|エラー|ボタン|入力方法|登録方法", normalized):
        from ui.chat_plan_reason import reason_reply

        reason_key = _key(participant_id, "pending_plan_reason")
        reason_question = st.session_state.get(reason_key)
        if reason_question is None and st.session_state.get(guide_key) == GuideTopic.REASON:
            reason_question = "計画の理由を知りたい"
        short_reason_reply = normalize(message).rstrip("。!? ")
        is_reason_clarification = any(short_reason_reply == normalize(t.title) for t in targets.values()) or bool(
            re.fullmatch(r"今日|明日|明後日|[月火水木金土日]曜日?|(?:\d{4}[-/年])?\d{1,2}[/月]\d{1,2}日?", short_reason_reply))
        query = f"{reason_question} {message}" if reason_question and is_reason_clarification else scoped_message
        if re.search(r"(?:なぜ|どうして|なんで).{0,12}(?:この日|その日)", normalized):
            selected_id = st.session_state.get(_key(participant_id, "selected_item_id"))
            selected = next((item for item in items if item.id == selected_id and not item.is_cancelled), None)
            if selected is not None and selected.study_target_id in targets:
                query += f" {study_date(selected):%m/%d} {targets[selected.study_target_id].title}"
        try:
            reason_answer, clarify = reason_reply(
                message=query,
                participant_id=participant_id,
                db_path=db_path,
                status=plan_status,
                targets=targets,
                today=to_jst(now).date(),
            )
        except (sqlite3.Error, ValueError):
            logger.exception("Could not read saved plan reasons")
            _append_message(participant_id, "assistant", "計画の配分理由を確認できなかったよ。もう一度読み込んでね。")
            return
        if reason_answer is not None:
            st.session_state[guide_key] = GuideTopic.REASON
            if clarify:
                st.session_state[reason_key] = query
            else:
                st.session_state.pop(reason_key, None)
            _append_message(participant_id, "assistant", reason_answer)
            return

    # A literal task title in a slash command may itself contain question words.
    explicit_target = is_command and action is not None and any(
        report in {
            targets[item.study_target_id].title,
            format_plan_item_work(item=item, target=targets[item.study_target_id]),
        }
        for item in candidates
    )
    previous_guide = st.session_state.get(guide_key)
    topic = (
        None
        if explicit_target or correction_request or choice_topic is not None
        else guide_topic(
            message,
            previous=previous_guide,
            pending=pending_topic,
            would_report=action is not None or ambiguous,
            would_adjust=companion.may_read_destination(
                message, now=now, report=action is not None
            ),
        )
    )
    if (advice or move) and not operation and action is None:
        starting = topic == GuideTopic.START and not (
            (has_app_context(normalized) and not is_onboarding_request(normalized))
            or candidates or reports_difficulty(normalized)
            or refers_back(normalized) or unscheduled_study_method(normalized)
        )
        if not starting and topic not in {
            GuideTopic.SCHEDULE_EDIT, GuideTopic.REPLAN, GuideTopic.ARCHIVE,
            GuideTopic.INDEX, GuideTopic.REASON, GuideTopic.MANA,
            GuideTopic.MANA_COMMANDS, GuideTopic.MANA_ADVICE, GuideTopic.MANA_REFLECTION,
            GuideTopic.MANA_REMAINDER,
        }:
            topic = None
    if (outside or mixed) and not explicit_target and (
        not operation or topic in {None, GuideTopic.INTENT, GuideTopic.UNKNOWN}
    ):
        answer = ONE_TOPIC if advice and (mixed or has_app_context(normalized)) else OUTSIDE
        _append_message(participant_id, "assistant", answer)
        return
    if topic is not None:
        guide_message = message
        if (
            topic == GuideTopic.ARCHIVE and previous_choices is not None
            and previous_choices.topic == topic and is_guide_reference(message)
        ):
            guide_message = previous_choices.message
        _show_guide(
            topic=topic, message=guide_message, db_path=db_path, participant_id=participant_id,
            now=now, plan_status=plan_status, items=items, targets=targets,
            outside=outside and has_separate_request(normalized),
        )
        if topic == GuideTopic.TODAY and pending_topic is None and not st.session_state.get(_key(participant_id, "selected_item_id")):
            st.session_state[context_key] = AdviceContext(to_jst(now).date())
        return
    st.session_state.pop(guide_key, None)
    st.session_state.pop(followup_key, None)
    st.session_state.pop(_key(participant_id, "pending_plan_reason"), None)

    if correction_request:
        options = _list_correction_options(db_path, participant_id, targets)
        st.session_state.pop(pending_key, None)
        st.session_state[correction_key] = bool(options)
        _append_message(
            participant_id,
            "assistant",
            "どの記録を直す？下の一覧から選んでね。"
            if options
            else "訂正できる保存済みの記録が見つからなかったよ。",
        )
        return

    if (
        not (is_command or advice or move or operation or outside or mixed)
        and action is None
        and not other_request(normalized)
        and _handle_schedule(
            db_path=db_path, participant_id=participant_id, normalized=normalized, now=now,
            plan_status=plan_status, items=items, targets=targets, companion=companion,
            new_request=False,
        )
    ):
        return

    if companion.handle_text(
        message, now=now, report=action is not None or ambiguous, read_destination=not (advice or move),
        accept_confirmation=confirming,
    ):
        return

    if chat_reflection.waiting(participant_id) and not (
        is_command or move or outside or mixed or operation or _reflection_blocked(participant_id)
        or (advice and re.search(r"[?？]|教えて|相談したい", message))
    ):
        reflection = _reflection(db_path, participant_id, now, limits)
        if action is not None or ambiguous:
            _append_message(participant_id, "assistant", "実績にも記録する？ 記録する場合は「/完了」から選んでね。")
        else:
            reflection.answer(message)
        return

    if move and action is None and not operation and not outside and not mixed and _handle_schedule(
        db_path=db_path, participant_id=participant_id, normalized=normalized, now=now,
        plan_status=plan_status, items=items, targets=targets, companion=companion,
        new_request=move,
    ):
        return

    if is_command and action is None:
        _append_message(
            participant_id,
            "assistant",
            "ごめんね。そのコマンドは使えないよ。入力欄の上にある「コマンド」を確認してね。",
        )
        return

    if action is None and not ambiguous:
        reference = None
        if refers_back(normalized) or (
            reports_difficulty(normalized) and not has_app_context(normalized) and not candidates
        ):
            selected_id = st.session_state.get(_key(participant_id, "selected_item_id"))
            selected = next((item for item in items if item.id == selected_id and not item.is_cancelled), None)
            reference = st.session_state.get(context_key)
            if selected is not None and (
                reference is None or normalized.startswith(("選んだ", "選択中"))
            ):
                reference = AdviceContext(study_date(selected), selected.id)
        if operation:
            answer = "いま開いている画面の名前を教えてくれる？"
        elif unscheduled_study_method(normalized) and not (has_app_context(normalized) or reference):
            answer = OUTSIDE
        elif not advice:
            answer = OUTSIDE if other_request(normalized) or is_imperative(normalized) else CLARIFY
        elif submission_id is None:
            answer = UNAVAILABLE
        else:
            answer = _reply_to_advice(
                db_path=db_path, participant_id=participant_id, submission_id=submission_id,
                question=scoped_message, normalized=normalized, now=now,
                items=items, targets=targets, reference=reference, limits=limits,
            )
        if answer is not None:
            _append_message(participant_id, "assistant", answer)
        return

    if action == StudyResultStatus.NOT_DONE and not ambiguous:
        _append_message(participant_id, "assistant", "取り組んでいない予定は記録しなくて大丈夫だよ。")
        return
    st.session_state.pop(pending_key, None)
    st.session_state.pop(correction_key, None)
    position_match = (
        _POSITION_PATTERN.search(source_details)
        if action == StudyResultStatus.PARTIAL
        else None
    )
    position = int(position_match.group(1)) if position_match else None

    try:
        day = report_day(source_details, to_jst(now).date())
        clock = _requested_time(source_details)
        clock_range = _CLOCK_RANGE.search(source_details)
        end_clock = _requested_time(clock_range[1]) if clock_range else None
        if len(list(_TIME.finditer(source_details))) > (2 if clock_range else 1):
            raise ValueError("Conflicting report times")
    except ValueError:
        _append_message(participant_id, "assistant", "予定の日付と時刻を確認してね。")
        return

    selected_id = st.session_state.get(_key(participant_id, "selected_item_id"))
    selected_group = st.session_state.get(_key(participant_id, "selected_group"))
    selected_items = [item for item in available if item.id == selected_id] or list(selected_group or ())
    if day is not None and selected_id is not None and not selected_items:
        _append_message(participant_id, "assistant", "選んだ予定の内容が変わったよ。学習計画から選び直してね。")
        return
    if day is not None and selected_items and any(study_date(item) != day for item in selected_items):
        _append_message(participant_id, "assistant", "選んだ予定と報告の日付が違うよ。学習計画から選び直してね。")
        return

    scoped_items = [
        item for item in available
        if (day is None or study_date(item) == day)
        and (clock is None or (item.start_at is not None and to_jst(item.start_at).time() == clock.start))
        and (end_clock is None or (item.end_at is not None and to_jst(item.end_at).time() == end_clock.start))
    ]
    if report:
        if ambiguous and len(mentioned_titles) > 1:
            candidates = [item for item in scoped_items if normalize(targets[item.study_target_id].title) in mentioned_titles]
        candidates = [item for item in candidates if item in scoped_items]
        if not candidates:
            _append_message(participant_id, "assistant",
                            f"{day:%m/%d}に該当する予定が見つからなかったよ。" if day else "該当する予定が見つからなかったよ。")
            return
        if selected_items and not any(item in selected_items for item in candidates):
            ambiguous = True

    if selected_group is not None and is_command and not arguments:
        if selected_group not in _recording_groups(items):
            _append_message(participant_id, "assistant", "選んだ予定の内容が変わったよ。学習計画から選び直してね。")
            return
        result_repository = StudyResultRepository(db_path)
        existing_results = result_repository.list_plan_results(
            participant_id=participant_id, plan_id=selected_group[0].plan_id,
        )
        pending_ids = tuple(item.id for item in selected_group if item.id not in existing_results)
        if not pending_ids:
            _reply_already_recorded(participant_id)
            return
        st.session_state[pending_key] = PendingReport(
            status=action, candidate_ids=pending_ids, text=message, group=selected_group,
        )
        _append_message(participant_id, "assistant", "まとめて記録する内容を確認して、保存してね。")
        return

    if not candidates and not scoped_items:
        _append_message(participant_id, "assistant", "記録できる予定が見つからなかったよ。")
        return

    if len(candidates) != 1 or ambiguous:
        preferred_id = (
            st.session_state.pop(_key(participant_id, "selected_item_id"), None)
            if is_command and not arguments
            else None
        )
        st.session_state[pending_key] = PendingReport(
            status=None if ambiguous else action,
            candidate_ids=tuple(item.id for item in (candidates or scoped_items)),
            candidate_items=tuple(candidates or scoped_items),
            preferred_id=preferred_id,
            end_position=position,
            text=message,
        )
        _append_message(
            participant_id, "assistant", "予定と記録する状態を確認してね。" if ambiguous else "どの予定を記録する？下の一覧から選んでね。"
        )
        return

    item = candidates[0]
    if StudyResultRepository(db_path).get_by_plan_item(
        participant_id=participant_id, plan_item_id=item.id
    ):
        _reply_already_recorded(participant_id)
        return

    target = targets[item.study_target_id]
    if action == StudyResultStatus.PARTIAL and item.range_end is not None and position == item.range_end:
        action, position = StudyResultStatus.COMPLETED, None
    if action == StudyResultStatus.PARTIAL and item.range_start is not None and position is not None and not (
        item.range_start <= position < item.range_end
    ):
        _append_message(participant_id, "assistant", f"この予定の範囲は{item.range_start}〜{item.range_end}だよ。終えた位置を確認してね。")
        return
    requires_minutes = _requires_minutes(db_path, participant_id, target)
    material_partial = (
        target.kind == StudyTargetKind.MATERIAL and action == StudyResultStatus.PARTIAL
    )
    if requires_minutes or (material_partial and position is None):
        st.session_state[pending_key] = PendingReport(
            action,
            (item.id,),
            item.id,
            position,
            message,
            candidate_items=(item,),
        )
        _append_message(
            participant_id,
            "assistant",
            "実際に取り組んだ時間を下から入力してね。"
            if requires_minutes
            else "最後に終えた位置を下から入力してね。",
        )
        return

    _record_and_reply(
        db_path=db_path,
        participant_id=participant_id,
        item=item,
        target=target,
        status=action,
        actual_end_position=position if material_partial else None,
        text=message,
    )


def _select_task(
    label: str,
    options: dict[int, str],
    *,
    key: str,
    preferred_id: int | None = None,
) -> int | None:
    ids = list(options)
    selected = st.session_state.get(key)
    if selected is not None and selected not in ids:
        st.session_state.pop(key, None)
    duplicate_labels = {
        label for label, count in Counter(options.values()).items() if count > 1
    }
    index = ids.index(preferred_id) if preferred_id in ids else None
    return st.selectbox(
        label,
        ids,
        format_func=lambda item_id: (
            f"{options[item_id]}（予定 #{item_id}）"
            if options[item_id] in duplicate_labels
            else options[item_id]
        ),
        index=index,
        key=key,
        placeholder="学習予定を選ぶ",
    )


def _result_fields(
    *,
    db_path: Path,
    participant_id: str,
    item: PlanItem,
    target: StudyTarget,
    status: StudyResultStatus,
    key: str,
    proposed_position: int | None = None,
    proposed_minutes: int | None = None,
) -> tuple[int | None, int | None, bool]:
    position = minutes = None
    if target.kind == StudyTargetKind.MATERIAL and status == StudyResultStatus.PARTIAL:
        assert item.range_start is not None and item.range_end is not None
        minimum, maximum = item.range_start, item.range_end - 1
        if minimum > maximum:
            st.warning("この予定の範囲では「途中まで」を記録できません。")
            return None, None, False
        saved_position = st.session_state.get(f"{key}_position")
        if saved_position is not None and not minimum <= saved_position <= maximum:
            st.session_state.pop(f"{key}_position", None)
        position = st.number_input(
            "最後に完了した位置",
            min_value=minimum,
            max_value=maximum,
            value=proposed_position
            if proposed_position is not None and minimum <= proposed_position <= maximum
            else minimum,
            step=1,
            key=f"{key}_position",
            persist_state="session",
        )
    if target.kind == StudyTargetKind.THEME:
        required = _requires_minutes(db_path, participant_id, target, previous_minutes=proposed_minutes)
        if required or st.checkbox(
            "実際に取り組んだ時間も記録する",
            value=proposed_minutes is not None,
            key=f"{key}_include_minutes",
            persist_state="session",
        ):
            minutes = st.number_input(
                "実際に取り組んだ時間（分）",
                min_value=0,
                value=proposed_minutes or 0,
                step=5,
                key=f"{key}_minutes",
                persist_state="session",
            )
    return position, minutes, True


def _render_group_record(
    *,
    db_path: Path,
    participant_id: str,
    group: tuple[PlanItem, ...],
    unrecorded: tuple[PlanItem, ...],
    target: StudyTarget,
    pending: PendingReport,
    key: str,
) -> None:
    st.markdown(f"**{_group_label(group, target)}**")
    status = pending.status
    st.caption(f"「{_STATUS_LABELS[status]}」で未記録の{len(unrecorded)}件に記録します。すでにある記録はそのままです。")
    last_item_id = position = minutes = None
    last_completed = False
    valid = True
    if status == StudyResultStatus.PARTIAL:
        last_item_id = st.selectbox(
            "最後に取り組んだ予定",
            [item.id for item in unrecorded],
            format_func=lambda item_id: _task_label(next(item for item in unrecorded if item.id == item_id), {target.id: target}),
            key=f"{key}_last",
        )
        last = next(item for item in unrecorded if item.id == last_item_id)
        if target.kind == StudyTargetKind.MATERIAL:
            maximum = last.range_end - int(last == unrecorded[-1])
            if maximum < last.range_start:
                st.warning("この枠の途中までを記録できません。最後に完了した枠を選んでください。")
                valid = False
            else:
                position = st.number_input(
                    "最後に完了した位置", min_value=last.range_start, max_value=maximum,
                    value=last.range_start, step=1, key=f"{key}_{last.id}_position",
                )
        elif last != unrecorded[-1]:
            last_completed = st.checkbox("最後に取り組んだ予定も完了した", key=f"{key}_{last.id}_completed")
        st.caption("それより前の未記録の予定を完了、後の予定を未着手として記録します。")

    if target.kind == StudyTargetKind.THEME and status != StudyResultStatus.NOT_DONE:
        required = _requires_minutes(db_path, participant_id, target)
        if required or st.checkbox("実際に取り組んだ合計時間も記録する", key=f"{key}_include_minutes"):
            minutes = st.number_input("実際に取り組んだ合計時間（分）", min_value=0, value=0, step=5, key=f"{key}_minutes")
            st.caption("合計時間は取り組んだ予定の予定時間に応じて配分します。")

    if not st.button("まとめて記録を保存", type="primary", disabled=not valid, key=f"{key}_save"):
        return
    now = now_jst()
    try:
        results = StudyResultService(db_path=db_path).record_group(
            participant_id=participant_id, group=group,
            unrecorded_ids=tuple(item.id for item in unrecorded), status=status,
            last_item_id=last_item_id, actual_end_position=position,
            last_item_completed=last_completed, actual_minutes=minutes, now=now,
        )
    except StudyResultAlreadyExistsError:
        _reply_already_recorded(participant_id)
        st.rerun()
    except Exception:
        logger.exception("Grouped study result could not be saved")
        _append_message(participant_id, "assistant", "まとめて記録できなかったよ。予定の範囲や記録の順番を確認してね。")
        st.rerun()

    counts = Counter(result.status for result in results)
    summary = "、".join(f"{_STATUS_LABELS[status]} {count}件" for status, count in counts.items())
    encouragement, reactions = ("", ())
    if any(has_study(result.status, result.actual_minutes) for result in results):
        encouragement, reactions = _growth_feedback(db_path, participant_id, study_date(group[0]), now)
    if status == StudyResultStatus.NOT_DONE:
        encouragement = "教えてくれてありがとう。"
    elif status == StudyResultStatus.COMPLETED:
        encouragement = "おつかれさま！"
    _append_message(
        participant_id, "assistant", f"{target.title}の{len(results)}件をまとめて記録したよ。{summary}。{encouragement}",
        completion_stamp=all(result.status == StudyResultStatus.COMPLETED for result in results),
        reactions=reactions,
    )
    st.session_state.pop(_key(participant_id, "pending_report"), None)
    # Keep the ordinary reflection/remaining-work flow. For unfinished batches
    # the first unfinished member is the next work to consider rescheduling.
    result = next((result for result in results if result.status != StudyResultStatus.COMPLETED), results[-1])
    item = next(item for item in unrecorded if item.id == result.plan_item_id)
    st.session_state[_key(participant_id, "advice_context")] = AdviceContext(study_date(item), item.id)
    try:
        _companion(db_path, participant_id).after_record(item, target, result, now=now_jst(), text=pending.text)
    except Exception:
        logger.exception("Grouped results were saved but chat follow-up failed")
    st.rerun()


def _render_pending_form(
    *,
    db_path: Path,
    participant_id: str,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    pending: PendingReport,
) -> None:
    result_repository = StudyResultRepository(db_path)
    existing_results = (
        result_repository.list_plan_results(participant_id=participant_id, plan_id=items[0].plan_id)
        if items else {}
    )
    moved_sources = scheduled_remainder_sources(items)
    if pending.candidate_items and any(
        item not in items or item.id in moved_sources for item in pending.candidate_items
    ):
        st.warning("予定の内容が変わりました。選び直してください。")
        return
    candidates = {
        item.id: item
        for item in items
        if not item.is_cancelled
        and item.id not in moved_sources
        and item.study_target_id in targets
        and item.id in pending.candidate_ids
        and item.id not in existing_results
    }
    if pending.group:
        if pending.group not in _recording_groups(items) or tuple(
            item.id for item in pending.group if item.id in candidates
        ) != pending.candidate_ids:
            st.warning("選択した予定や記録の状態が変わりました。学習計画から選び直してください。")
            return
        target = targets.get(pending.group[0].study_target_id)
        if target is None or target.archived_at is not None:
            st.warning("この学習内容は記録できません。")
            return
        unrecorded = tuple(item for item in pending.group if item.id in candidates)
        _render_group_record(
            db_path=db_path, participant_id=participant_id, group=pending.group,
            unrecorded=unrecorded, target=target, pending=pending,
            key=_key(participant_id, f"record_{pending.status.value}_{pending.token}_group_{pending.group[0].id}"),
        )
        return
    if not candidates:
        st.caption("記録できる予定がありません。")
        return

    if pending.status is None:
        status = st.selectbox(
            "完了した範囲", [StudyResultStatus.COMPLETED, StudyResultStatus.PARTIAL],
            format_func={StudyResultStatus.COMPLETED: "予定の範囲すべて",
                         StudyResultStatus.PARTIAL: "最後に終えた位置を指定"}.__getitem__,
            index=None if pending.text else 0, key=_key(participant_id, f"record_{pending.token}_status"),
        )
        if status is None:
            st.caption(" / ".join(_task_label(item, targets) for item in candidates.values()))
            return
        pending = replace(pending, status=status)

    key = _key(participant_id, f"record_{pending.status.value}_{pending.token}")
    options = {item.id: _task_label(item, targets) for item in candidates.values()}
    groups = {}
    for group in _recording_groups(items):
        target = targets.get(group[0].study_target_id)
        if target is None or target.archived_at is not None:
            continue
        unrecorded = tuple(item for item in group if item.id not in existing_results)
        if len(unrecorded) >= 2 and all(item.id in candidates for item in unrecorded):
            group_key = -group[0].id
            groups[group_key] = (group, unrecorded)
            options[group_key] = f"まとめて記録｜{_group_label(group, target)}"
    item_id = _select_task(
        f"「{_STATUS_LABELS[pending.status]}」として記録する学習予定",
        options, key=f"{key}_task", preferred_id=pending.preferred_id,
    )
    if item_id is None:
        return
    if item_id in groups:
        group, unrecorded = groups[item_id]
        _render_group_record(
            db_path=db_path, participant_id=participant_id, group=group, unrecorded=unrecorded,
            target=targets[group[0].study_target_id], pending=pending,
            key=f"{key}_group_{group[0].id}",
        )
        return
    item = candidates[item_id]
    position, minutes, valid = _result_fields(
        db_path=db_path,
        participant_id=participant_id,
        item=item,
        target=targets[item.study_target_id],
        status=pending.status,
        key=f"{key}_{item.id}",
        proposed_position=pending.end_position,
    )
    if not st.button(
        "記録を保存", type="primary", disabled=not valid, key=f"{key}_{item.id}_save"
    ):
        return
    if _record_and_reply(
        db_path=db_path,
        participant_id=participant_id,
        item=item,
        target=targets[item.study_target_id],
        status=pending.status,
        actual_end_position=position,
        actual_minutes=minutes,
        text=pending.text,
    ):
        st.session_state.pop(_key(participant_id, "pending_report"), None)
    st.rerun()


def _render_correction(
    *,
    db_path: Path,
    participant_id: str,
    targets: dict[int, StudyTarget],
) -> None:
    key = _key(participant_id, "correction")
    options = _list_correction_options(db_path, participant_id, targets)
    if not options:
        st.caption("訂正できる記録がありません。")
        return
    item_id = _select_task("訂正する記録", options, key=f"{key}_task")
    if item_id is None:
        return

    result_repository = StudyResultRepository(db_path)
    previous = result_repository.get_by_plan_item(
        participant_id=participant_id, plan_item_id=item_id
    )
    item = result_repository.get_plan_item(
        participant_id=participant_id, plan_item_id=item_id
    )
    if previous is None or item is None or item.study_target_id not in targets:
        st.warning("訂正対象の記録や学習内容が見つかりません。")
        return
    target = targets[item.study_target_id]
    statuses = list(_STATUS_LABELS)
    correction_labels = {**_STATUS_LABELS, StudyResultStatus.NOT_DONE: "完了記録を取り消す",
                         StudyResultStatus.PARTIAL: "完了した範囲を修正"}
    status = st.selectbox(
        "訂正後の結果",
        statuses,
        format_func=correction_labels.__getitem__,
        index=statuses.index(previous.status),
        key=f"{key}_{item_id}_status",
    )
    previous_details = [_STATUS_LABELS[previous.status]]
    if previous.actual_end_position is not None:
        previous_details.append(f"{previous.actual_end_position}まで")
    if previous.actual_minutes is not None:
        previous_details.append(f"{previous.actual_minutes}分")
    st.caption("現在の記録  " + "・".join(previous_details))

    key = f"{key}_{item_id}_{status.value}"
    position, minutes, valid = _result_fields(
        db_path=db_path,
        participant_id=participant_id,
        item=item,
        target=target,
        status=status,
        key=key,
        proposed_position=previous.actual_end_position,
        proposed_minutes=previous.actual_minutes,
    )
    if status == previous.status == StudyResultStatus.COMPLETED:
        position = previous.actual_end_position
    if (previous.status, previous.actual_end_position, previous.actual_minutes) != (
        status,
        position,
        minutes,
    ) and item_id in scheduled_remainder_sources(
        PlanRepository(db_path).list_items(
            participant_id=participant_id,
            plan_id=item.plan_id,
        )
    ):
        st.caption("進捗の訂正が保存されると、未記録の残り予定は取り消されます。")
    transfer_options = result_repository.transfer_options(previous, item, now_jst())
    if transfer_options:
        with st.expander("記録する予定を変更"):
            options = {entry.id: _task_label(entry, targets) for entry in transfer_options}
            destination_id = _select_task("正しい学習予定", options, key=f"{key}_transfer")
            if st.button("選んだ予定に記録を移す", key=f"{key}_move", disabled=destination_id is None):
                try:
                    result_repository.transfer_result(
                        participant_id=participant_id, previous=previous, source=item,
                        destination=next(entry for entry in transfer_options if entry.id == destination_id),
                        now=now_jst(),
                    )
                except (sqlite3.Error, DomainValidationError, PlanningDataChangedError):
                    st.warning("予定が変わりました。正しい予定を選び直してください。")
                else:
                    st.session_state.pop(_key(participant_id, "correcting"), None)
                    _append_message(participant_id, "assistant", "選んだ予定に記録を移したよ。")
                    st.rerun()
    confirmed = st.checkbox(
        "この内容で記録を訂正する",
        key=f"{key}_{position}_{minutes}_confirmed",
    )
    if not st.button(
        "訂正を保存",
        type="primary",
        disabled=not (confirmed and valid),
        key=f"{key}_save",
    ):
        return
    try:
        StudyResultService(db_path=db_path).correct(
            participant_id=participant_id,
            plan_item_id=item_id,
            status=status,
            actual_end_position=position,
            actual_minutes=minutes,
            time_feeling=previous.time_feeling,
            memo=previous.memo,
            now=now_jst(),
            retract=status == StudyResultStatus.NOT_DONE,
        )
    except StudyResultCorrectionOrderError:
        st.error("教材の現在の進捗から順番に訂正してください。")
        return
    except StudyResultCorrectionLockedError:
        st.error("同じ教材の後の予定に実績があるため、この記録は訂正できません。")
        return
    except Exception:
        logger.exception("Study result correction failed")
        st.error("記録を訂正できませんでした。入力内容を確認してください。")
        return
    _append_message(
        participant_id,
        "assistant",
        f"{format_plan_item_work(item=item, target=target)}の記録を更新したよ。",
    )
    st.session_state.pop(_key(participant_id, "correcting"), None)
    st.rerun()



def _render_guide_choices(
    choices: GuideChoices, *, input_chars: int
) -> GuideLink | GuideTopic | GuideDraft | None:
    reply = choices.reply
    selected = None
    topics = reply.topics
    all_menu_topics = tuple(topic for _, group in GUIDE_MENU_GROUPS for topic in group)
    mana_menu_topics = tuple(topic for _, group in MANA_MENU_GROUPS for topic in group)
    if topics == all_menu_topics:
        menu_groups = GUIDE_MENU_GROUPS
    elif topics == mana_menu_topics:
        menu_groups = MANA_MENU_GROUPS
    elif choices.topic == GuideTopic.RECORD:
        menu_groups = (("記録方法を選ぶ", topics[:3]), (None, topics[3:]))
    else:
        menu_groups = ((None, topics),)
    with st.container(
        key=f"mana-guide-panel-{choices.token}", border=True, gap="xsmall"
    ):
        command = getattr(reply, "draft_command", None)
        draft = (
            command
            if command in _COMMAND_DETAILS and len(command) <= input_chars
            else None
        )
        if draft is not None and st.button(
            f"「{draft}」を入力欄に入れる",
            key=f"guide-{choices.token}-draft",
            type="primary",
            width="stretch",
            wrap=True,
            icon=":material/edit_note:",
        ):
            selected = GuideDraft(draft)
        # A result-recording help offers the result choices before the optional page link.
        link = reply.link
        link_after_topics = choices.topic == GuideTopic.RECORD
        if (
            link is not None
            and not link_after_topics
            and st.button(
                link.label,
                key=f"guide-{choices.token}-link",
                type="secondary" if draft else "primary",
                width="stretch",
                wrap=True,
                icon=":material/arrow_forward:",
                icon_position="right",
            )
        ):
            selected = link
        for heading, group in menu_groups:
            if heading is not None:
                st.markdown(f"**{heading}**")
            for offset in range(0, len(group), 2):
                row = group[offset : offset + 2]
                columns = st.columns(len(row), gap="xsmall", wrap=False)
                for column, topic in zip(columns, row, strict=True):
                    with column:
                        if st.button(
                            GUIDE_BUTTON_LABELS[topic],
                            key=f"guide-{choices.token}-{topic.value}",
                            width="stretch",
                            wrap=True,
                        ):
                            selected = topic
        if (
            link is not None
            and link_after_topics
            and st.button(
                link.label,
                key=f"guide-{choices.token}-link",
                width="stretch",
                wrap=True,
                icon=":material/arrow_forward:",
                icon_position="right",
            )
        ):
            selected = link
    # Reveal a new help panel on short screens without locking the scroll position.
    st.html(
        f"""<script>
        (() => {{
            const key = {json.dumps(f"st-key-mana-guide-panel-{choices.token}")};
            const isMenu = {json.dumps(topics in (all_menu_topics, mana_menu_topics))};
            if (window.manasukeShownGuide === key) return;
            setTimeout(() => {{
                const panel = document.querySelector("." + key);
                const history = document.querySelector(".st-key-manasuke-chat-history");
                if (!panel || !history || !history.clientHeight) return;
                const p = panel.getBoundingClientRect();
                const h = history.getBoundingClientRect();
                const answer = Array.from(history.querySelectorAll('[data-testid="stChatMessage"]')).at(-1);
                const first = !isMenu && answer ? answer.getBoundingClientRect() : p;
                const delta = p.bottom - first.top > h.height || first.top < h.top
                    ? first.top - h.top - 4
                    : Math.max(0, p.bottom - h.bottom + 4);
                history.scrollTop += delta;
                window.manasukeShownGuide = key;
            }}, 120);
        }})();
        </script>""",
        unsafe_allow_javascript=True,
    )
    return selected


def _followup_from_home(path, owner, today, items, targets) -> None:
    relevant = {item.study_target_id for item in items if not item.is_cancelled and study_date(item) == today
                and item.study_target_id in targets and targets[item.study_target_id].archived_at is None}
    if not relevant:
        return
    try:
        memory = ReflectionMemory(path, owner).related(today, relevant, before_today=True)
        insight = next((entry for entry in memory.insights if entry.study_day >= (today - timedelta(days=7)).isoformat()), None)
        if (insight and isinstance(insight.key, int) and insight.target_id is not None and
            ReflectionRepository(path).claim_presentation(owner, "followup", f"{insight.key}:{insight.version}", today)):
            _append_message(owner, "assistant", "", memory_followup=(insight.key, insight.version, insight.target_id, today))
    except sqlite3.Error:
        logger.warning("Could not load reflection follow-up")


def _memory_followup_text(path: Path, owner: str, today: date, reference: tuple[int, int, int, date],
                          targets: dict[int, StudyTarget]) -> str | None:
    key, version, target_id, offered_on = reference
    if offered_on != today or target_id not in targets:
        return None
    try:
        context = ReflectionMemory(path, owner).related(today, {target_id}, before_today=True)
    except sqlite3.Error:
        return None
    entry = next((entry for entry in context.insights if (entry.key, entry.version) == (key, version)), None)
    return (f"{targets[target_id].title}の予定があるね。前に話した工夫「{entry.content}」を試してみる？"
            if entry is not None else None)


def _render_reflection_visual(path: Path, owner: str, now: datetime, visual: chat_reflection.ReflectionVisual,
                              cache: dict[date, dict[str, Fact]], *, current: bool) -> None:
    session_id, day, keys, sticker, proposal = visual.session_id, visual.day, visual.keys, visual.sticker, visual.proposal
    if keys and day not in cache:
        try:
            cache[day] = {fact.fact_id: fact for fact in collect_facts(path, owner, day, now)}
        except (sqlite3.Error, ValueError):
            cache[day] = {}
    awarded = False
    for key in keys:
        fact = cache.get(day, {}).get(key)
        if fact is None:
            continue
        if fact.event_key:
            claim_key = _key(owner, "reflection_celebration")
            if st.session_state.get(claim_key) != (session_id, fact.event_key):
                try:
                    claimed = ReflectionRepository(path).claim_presentation(owner, "milestone", fact.event_key, day)
                except sqlite3.Error:
                    claimed = False
                if not claimed:
                    continue
                st.session_state[claim_key] = (session_id, fact.event_key)
            awarded = True
        with st.container(border=True, gap="xxsmall"):
            st.text(fact.display())
    if awarded or (current and sticker == "achievement" and keys):
        st.html('<img src="./app/static/mana-complete.png" alt="マナのお祝い" width="80" '
                'style="max-width:100%;height:auto">')
    elif current and sticker == "encouragement":
        st.html('<img src="./app/static/mana-avatar.png" alt="マナの労い" width="56" '
                'style="max-width:100%;height:auto">')
    if proposal is not None and current:
        try:
            if ReflectionMemory(path, owner).preference() != (True, proposal.revision):
                return
        except sqlite3.Error:
            return
        offering = _key(owner, f"memory-{session_id}-{proposal.turn}")
        if offering not in st.session_state:
            st.text(proposal.text)
            label = "この気づきに更新" if proposal.replacement else "この気づきを保存"
            if st.button(label, key=offering + "-save"):
                success = confirm_proposal(path, owner, proposal, now)
                st.session_state[offering] = True
                _append_message(owner, "assistant", "勉強の工夫を保存したよ。" if success else
                                "保存できなかったよ。保存設定や過去の記録を確認してね。")
                st.rerun()
            if st.button("保存しない", key=offering + "-skip", type="tertiary"):
                st.session_state[offering] = True
                st.rerun()


def render_chat(
    *,
    participant_id: str,
    db_path: str | Path,
    current_page: str | None = None,
) -> None:
    database_path = Path(db_path)
    try:
        plan_status, items, targets = _plan_data(database_path, participant_id)
    except (sqlite3.Error, ValueError, DomainValidationError):
        logger.exception("Could not load chat plan data")
        plan_status, items, targets = None, [], {}
    try:
        limits = get_chat_limits()
    except ConfigurationError:
        limits = None
    st.html(
        """
        <style>
        :root {
            --manasuke-chat-width: clamp(21rem, 34vw, 30rem);
        }

        section[data-testid="stSidebar"] {
            box-sizing: border-box;
            background: #f8f9fd;
            border-left: 1px solid #e1e5ef;
            box-shadow: -8px 0 24px rgba(32, 48, 56, 0.08);
            z-index: 1001;
        }

        [data-testid="stSidebarContent"] {
            display: flex;
            flex-direction: column;
            height: 100dvh;
            overflow: hidden;
        }

        [data-testid="stSidebarUserContent"] {
            flex: 1 1 0;
            min-height: 0;
            padding-bottom: 1rem;
        }

        [data-testid="stSidebarUserContent"] div:has(.st-key-manasuke-chat-history) {
            height: 100%;
            min-height: 0;
        }

        [data-testid="stSidebarUserContent"] div:has(> .st-key-manasuke-chat-history) {
            flex: 1 1 0;
            height: auto;
            overflow: hidden;
        }

        .st-key-manasuke-chat-history {
            justify-content: safe flex-end;
            min-height: 0;
            overflow-y: auto;
        }

        .st-key-manasuke-chat-history code,
        .st-key-manasuke-chat-history [data-testid="stText"] {
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }

        /* Help choices are a full-width panel, separate from the chat bubble. */
        [class*="st-key-mana-guide-panel-"] [data-testid="stMarkdownContainer"]:not(button [data-testid="stMarkdownContainer"]) p {
            color: #25314a;
            font-size: 0.9rem;
        }

        [class*="st-key-mana-guide-panel-"] [data-testid="stMarkdownContainer"] strong {
            font-weight: 650;
        }

        [class*="st-key-mana-guide-panel-"] [data-testid="stColumn"] {
            min-width: 0 !important;
        }

        [class*="st-key-mana-guide-panel-"] [data-testid="stButton"] button {
            min-height: 3rem;
            min-width: 0;
            padding: 0.5rem 0.65rem;
            border-radius: 0.6rem;
        }

        [class*="st-key-mana-guide-panel-"] [data-testid="stButton"] button p {
            font-size: 0.95rem;
            line-height: 1.35;
            white-space: normal;
            overflow-wrap: anywhere;
        }

        [class*="st-key-mana-guide-panel-"] button[data-testid="stBaseButton-secondary"] {
            background: #fff;
            color: #25314a;
            border: 1px solid #b9c3d8;
        }

        [class*="st-key-mana-guide-panel-"] button[data-testid="stBaseButton-secondary"]:hover {
            background: #eef1ff;
            border-color: #5365d9;
            color: #3545b4;
        }

        [class*="st-key-mana-guide-panel-"] button:focus-visible {
            outline: 2px solid #5365d9;
            outline-offset: 2px;
        }

        .st-key-manasuke-chat-actions {
            max-height: min(23rem, 45dvh);
            overflow-y: auto;
        }

        [data-testid="stSidebar"] [data-testid="stChatInputTextArea"]:placeholder-shown {
            height: auto;
        }

        #manasuke-command-suggestions {
            position: fixed;
            z-index: 1004;
            box-sizing: border-box;
            overflow-y: auto;
            padding: 0.25rem;
            border: 1px solid #d5dbe9;
            border-radius: 0.75rem;
            background: #ffffff;
            box-shadow: 0 5px 20px rgba(32, 48, 56, 0.14);
        }

        #manasuke-command-suggestions button {
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 0.3rem 0.65rem;
            width: 100%;
            padding: 0.6rem 0.7rem;
            border: 0;
            border-radius: 0.45rem;
            color: #25314a;
            background: transparent;
            text-align: left;
            font: inherit;
            font-size: 0.875rem;
            cursor: pointer;
        }

        #manasuke-command-suggestions button[aria-selected="true"],
        #manasuke-command-suggestions button:hover {
            background: #e9ecff;
        }

        #manasuke-command-suggestions .manasuke-command-name {
            color: #5365d9;
            font-weight: 600;
        }

        [data-testid="stSidebarCollapseButton"] {
            visibility: visible !important;
            position: absolute;
            top: 0.5rem;
            right: 0.75rem;
            z-index: 1003;
        }

        body:has(section[data-testid="stSidebar"][aria-expanded="false"])
            header[data-testid="stHeader"] {
            display: block !important;
            position: fixed !important;
            inset: 0 0 auto;
            width: 100vw;
            height: 0;
            min-height: 0 !important;
            overflow: visible;
            background: transparent;
            pointer-events: none;
            z-index: 1002;
        }

        body:has(section[data-testid="stSidebar"][aria-expanded="false"])
            [data-testid="stToolbar"] {
            display: block !important;
            width: 100vw !important;
            height: 0 !important;
            overflow: visible;
            pointer-events: none;
        }

        [data-testid="stAppDeployButton"],
        [data-testid="stMainMenuButton"] {
            display: none !important;
        }

        body:has(section[data-testid="stSidebar"][aria-expanded="false"])
            [data-testid="stExpandSidebarButton"] {
            pointer-events: auto;
            position: fixed !important;
            top: auto;
            right: calc(0.75rem + env(safe-area-inset-right, 0px));
            bottom: calc(0.75rem + env(safe-area-inset-bottom, 0px));
            left: auto;
            width: auto !important;
            min-height: 2.75rem !important;
            display: flex !important;
            visibility: visible !important;
            z-index: 1003;
            padding-inline: 0.75rem;
            gap: 0.35rem;
            color: #25314a;
            border: 1px solid #d5dcf4;
            border-radius: 0.75rem;
            background: #eef1ff;
            box-shadow: 0 2px 8px rgba(32, 48, 56, 0.12);
        }

        [data-testid="stExpandSidebarButton"]::before {
            content: "";
            flex: 0 0 1.75rem;
            height: 1.75rem;
            background: url("./app/static/mana-avatar.png") center / contain no-repeat;
        }

        [data-testid="stExpandSidebarButton"]::after {
            content: "マナに聞く";
            font-size: 0.875rem;
        }

        [data-testid="stExpandSidebarButton"] > span {
            display: none;
        }

        [data-testid="stSidebarCollapsedControl"] {
            position: fixed;
            top: 0.5rem;
            right: 0.75rem;
            left: auto;
            z-index: 1002;
        }

        [data-testid="stToast"] {
            max-width: calc(100vw - 2rem);
        }

        /* Keep open command and confirmation menus above notifications. */
        body:has([data-testid="stPopoverBody"])
            [data-testid="stToastContainer"] {
            z-index: 1000059;
        }

        @media (max-width: 480px) {
            section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
                padding-top: 0 !important;
                padding-inline: 0 !important;
                padding-bottom: 0.75rem !important;
            }

            [class*="st-key-mana-guide-panel-"] [data-testid="stButton"] button {
                min-height: 2.75rem;
                padding: 0.35rem 0.3rem;
            }

            [class*="st-key-mana-guide-panel-"] [data-testid="stButton"] button p {
                font-size: 0.875rem;
            }

            [data-testid="stToast"] {
                padding-inline: 0.75rem;
            }
        }

        @media (max-width: 360px) {
            .st-key-manasuke-chat-example {
                display: none;
            }
        }

        @media (min-width: 769px) {
            body:has(section[data-testid="stSidebar"][aria-expanded="true"])
                [data-testid="stToastContainer"] {
                right: var(--manasuke-chat-width);
            }

            section[data-testid="stSidebar"][aria-expanded="true"] {
                position: fixed !important;
                inset: 0 0 0 auto !important;
                width: min(var(--manasuke-chat-width), 100%) !important;
                min-width: min(var(--manasuke-chat-width), 100%) !important;
                max-width: min(var(--manasuke-chat-width), 100%) !important;
                transform: none !important;
            }

            [data-testid="stMain"] {
                box-sizing: border-box;
                width: calc(100% - var(--manasuke-chat-width)) !important;
                margin-right: var(--manasuke-chat-width) !important;
                transition: width 180ms ease, margin-right 180ms ease;
            }

            body:has(section[data-testid="stSidebar"][aria-expanded="false"])
                [data-testid="stMain"] {
                width: 100% !important;
                margin-right: 0 !important;
            }
        }

        @media (max-width: 768px) {
            section[data-testid="stSidebar"][aria-expanded="true"] {
                position: fixed !important;
                inset: 0 0 0 auto !important;
                width: min(100%, 28rem) !important;
                min-width: min(100%, 28rem) !important;
                max-width: min(100%, 28rem) !important;
                transform: none !important;
            }

            [data-testid="stMain"] {
                box-sizing: border-box;
                width: 100% !important;
                margin-right: 0 !important;
            }
        }
        </style>
        """
    )
    # A callback queues one open request before the page reruns. Use the
    # native sidebar control so subsequent manual closing remains effective.
    close_request = st.session_state.pop(_key(participant_id, "close_sidebar"), None)
    open_request = st.session_state.pop(_key(participant_id, "open_sidebar"), None)
    if close_request:
        st.html(f"""<script>
            (() => {{
                if (window.manasukeCloseRequest === {json.dumps(close_request)}) return;
                window.manasukeCloseRequest = {json.dumps(close_request)};
                document.querySelector('[data-testid="stSidebar"][aria-expanded="true"] [data-testid="stSidebarCollapseButton"] button')?.click();
            }})();
            </script>""", unsafe_allow_javascript=True)
    elif request := open_request:
        st.html(
            f"""<script>
            (() => {{
                const request = "{request}";
                const open = () => {{
                    const sidebar = document.querySelector('section[data-testid="stSidebar"]');
                    if (sidebar?.getAttribute('aria-expanded') === 'true') return true;
                    const button = document.querySelector('button[data-testid="stExpandSidebarButton"]');
                    if (!sidebar || !button) return false;
                    button.click();
                    return true;
                }};
                if (open()) return;
                const observer = new MutationObserver(() => {{
                    if (open()) observer.disconnect();
                }});
                observer.observe(document.body, {{childList: true, subtree: true, attributes: true}});
                setTimeout(() => observer.disconnect(), 2000);
            }})();
            </script>""",
            unsafe_allow_javascript=True,
        )
    else:
        st.empty()
    selected_id = st.session_state.get(_key(participant_id, "selected_item_id"))
    selected = next((item for item in items if item.id == selected_id and not item.is_cancelled), None)
    if selected_id is not None and selected is None and plan_status and plan_status.next_plan:
        future_items = PlanRepository(database_path).list_items(
            participant_id=participant_id, plan_id=plan_status.next_plan.id
        )
        selected = next((item for item in future_items if item.id == selected_id and not item.is_cancelled), None)
    with st.sidebar:
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center", gap="xsmall"):
            st.markdown("#### マナ")
            open_help = st.button(
                "使い方を見る", key=_key(participant_id, "open_help"),
                icon=":material/help_outline:",
            )
        chosen_action = None
        chosen_guide = None
        input_chars = (limits or ChatLimits()).input_chars
        history = st.session_state.setdefault(
            _key(participant_id, "history"),
            [{"role": "assistant", "content": _WELCOME}],
        )
        now = now_jst()
        today = to_jst(now).date()
        initialized_key = _key(participant_id, "motivation_initialized")
        if not st.session_state.get(initialized_key):
            try:
                ManaMotivationRepository(database_path).reactions(participant_id, today)
            except (sqlite3.Error, ValueError):
                logger.exception("Could not initialize Mana reactions")
            else:
                st.session_state[initialized_key] = True
        if week := st.session_state.pop(_key(participant_id, "report_from_home"), None):
            _show_weekly_report(database_path, participant_id, week, today)
        reflection_prefix = _state_prefix(participant_id)
        if st.session_state.get(reflection_prefix + "reflection_offer_day") not in {None, today}:
            if chat_reflection.session(participant_id) is None:
                st.session_state.pop(reflection_prefix + "reflection_choices", None)
            st.session_state.pop(reflection_prefix + "reflection_offer_day", None)
        if (entry := st.session_state.pop(_key(participant_id, "reflection_entry"), None)) and (
            is_authenticated() and current_participant_id() == participant_id
        ):
            _reflection(database_path, participant_id, now, limits).handle(
                chat_reflection.START, entry=entry, pending=_reflection_blocked(participant_id),
            )
        active_reflection = chat_reflection.session(participant_id)
        current_reflection_choices = st.session_state.get(reflection_prefix + "reflection_choices")
        if active_reflection and active_reflection.day != today:
            with st.container(horizontal=True, gap="small"):
                st.caption(chat_reflection.day_label(active_reflection.day, today))
                if st.button(chat_reflection.NEW_DAY, key=_key(participant_id, "new_reflection_day"), type="tertiary"):
                    chosen_action = ("reflection", chat_reflection.NEW_DAY)
        elif active_reflection is None and current_reflection_choices is None and st.button(
            "今日の振り返り", key=_key(participant_id, "direct_reflection"), type="tertiary"
        ):
            chosen_action = ("direct_reflection", chat_reflection.START)
        if st.session_state.pop(_key(participant_id, "start_from_home"), False):
            if not (active_reflection or current_reflection_choices or _reflection_blocked(participant_id)):
                _followup_from_home(database_path, participant_id, today, items, targets)
            _handle_start_support(database_path, participant_id, plan_status, items, targets, now=now)
        consult_key = _key(participant_id, "consult_contents")
        suggestion_key = _key(participant_id, "suggested_contents")
        consult_retry_key = _key(participant_id, "consult_contents_retry")
        if st.session_state.pop(_key(participant_id, "consult_contents_start"), False):
            st.session_state[consult_key] = ""
            st.session_state.pop(suggestion_key, None)
            st.session_state.pop(consult_retry_key, None)
            _append_message(participant_id, "assistant", "何に向けて勉強したい？ 例：来週の数学のテスト")
        if open_help:
            _append_message(participant_id, "user", TOPIC_LABELS[GuideTopic.INDEX])
            _show_guide(
                topic=GuideTopic.INDEX, message=TOPIC_LABELS[GuideTopic.INDEX],
                db_path=database_path, participant_id=participant_id, now=now_jst(),
                plan_status=plan_status, items=items, targets=targets,
            )
            _keep_form_widgets(participant_id)
            st.rerun()
        if len(history) == 1 and history[0]["content"] == _WELCOME:
            with st.container(key="manasuke-chat-example", gap="xxsmall"):
                st.caption(f"質問例「{QUESTION_EXAMPLE}」")
        # Native autoscroll is useful for chat, but a tall help menu must
        # open at its first choice on a short viewport.
        guide_open = st.session_state.get(_key(participant_id, "guide_choices")) is not None
        report_open = bool(history and history[-1].get("report_week"))
        reflection_cards: dict[date, dict[str, Fact]] = {}
        with st.container(
            key="manasuke-chat-history", height=320 if report_open else 240,
            autoscroll=not guide_open, border=False,
        ):
            for message in history:
                followup = message.get("memory_followup")
                followup_text = None
                if followup:
                    followup_text = _memory_followup_text(database_path, participant_id, today, followup, targets)
                    if not followup_text:
                        continue
                is_mana = message["role"] == "assistant"
                with st.chat_message(
                    "マナ" if is_mana else message["role"],
                    avatar="/app/static/mana-avatar.png" if is_mana else None,
                ):
                    if followup_text:
                        st.text(followup_text)
                    elif week := message.get("report_week"):
                        try:
                            report = ManaMotivationRepository(database_path).report(participant_id, week)
                        except (sqlite3.Error, ValueError):
                            logger.exception("Could not load the weekly report")
                            st.write("週間レポートを読み込めなかったよ。")
                        else:
                            render_weekly_report(report)
                    else:
                        st.write(message["content"])
                    if (visual := message.get("reflection")) and active_reflection and visual.session_id == active_reflection.id:
                        _render_reflection_visual(
                            database_path, participant_id, now, visual, reflection_cards,
                            current=message.get("choices") == current_reflection_choices,
                        )
                    if message.get("plan_link") and current_page != PLAN_PAGE:
                        st.page_link(PAGE_TARGETS[PLAN_PAGE], label="学習計画を開く", icon=":material/event_note:")
                    stamp = message.get("completion_stamp")
                    if stamp is True:
                        # Older chat histories stored a flag for the original stamp.
                        stamp = _COMPLETION_STAMPS[0]
                    if stamp in _COMPLETION_STAMPS:
                        st.html(
                            f'<img src="./app/static/{quote(stamp)}" '
                            'alt="マナの完了スタンプ" width="144" '
                            'style="max-width: 100%; height: auto;">'
                        )
                    for reaction in message.get("reactions", ()):
                        render_reaction(reaction, celebrate=True)
                    choices = message.get("choices")
                    if choices is not None and is_current_choice(participant_id, choices):
                        starting = choices.topic == START_TOPIC
                        with st.container(horizontal=True, gap="small" if starting else "xxsmall"):
                            for label in choices.labels:
                                if st.button(
                                    label,
                                    key=f"chat-choice-{choices.token}-{label}",
                                    type=("primary" if label == START else "secondary") if starting else "tertiary",
                                ):
                                    chosen_action = (choices.topic, label)

                help_choices = message.get("guide_choices")
                if help_choices is not None and help_choices == st.session_state.get(
                    _key(participant_id, "guide_choices")
                ):
                    chosen_guide = _render_guide_choices(help_choices, input_chars=input_chars)

        if chosen_guide is not None:
            if isinstance(chosen_guide, GuideDraft):
                command = chosen_guide.command
                if command in _COMMAND_DETAILS and len(command) <= input_chars:
                    value = command + (" " if command in _REPORT_COMMANDS and len(command) < input_chars else "")
                    _fill_command(participant_id, value)
                    _keep_form_widgets(participant_id)
                    st.rerun()
            elif isinstance(chosen_guide, GuideLink):
                current_guide = st.session_state[_key(participant_id, "guide_choices")]
                if not chosen_guide.content_drafts:
                    _show_guide(
                        topic=current_guide.topic, message=current_guide.message,
                        db_path=database_path, participant_id=participant_id,
                        now=now_jst(), plan_status=plan_status, items=items, targets=targets,
                        outside=current_guide.outside, refresh=True,
                    )
                _open_guide_link(participant_id, chosen_guide, current_page)
            else:
                _append_message(participant_id, "user", GUIDE_BUTTON_LABELS[chosen_guide])
                _show_guide(
                    topic=chosen_guide, message=TOPIC_LABELS[chosen_guide], db_path=database_path,
                    participant_id=participant_id, now=now_jst(), plan_status=plan_status,
                    items=items, targets=targets,
                )
                _keep_form_widgets(participant_id)
                st.rerun()

        if chosen_action is not None:
            topic, label = chosen_action
            _handle_text(
                db_path=database_path,
                participant_id=participant_id,
                text=label,
                plan_status=plan_status,
                items=items,
                targets=targets,
                limits=limits,
                choice_topic=topic,
            )
            st.rerun()

        pending_key = _key(participant_id, "pending_report")
        correction_key = _key(participant_id, "correcting")
        pending = st.session_state.get(pending_key)
        correcting = st.session_state.get(correction_key)
        if plan_status is None:
            _keep_form_widgets(participant_id)
        if plan_status is not None and (pending is not None or correcting):
            with st.container(key="manasuke-chat-actions", border=True):
                if st.button(
                    "閉じる", key=_key(participant_id, "dismiss"), type="tertiary"
                ):
                    st.session_state.pop(pending_key, None)
                    st.session_state.pop(correction_key, None)
                    st.rerun()

                if correcting:
                    _render_correction(
                        db_path=database_path,
                        participant_id=participant_id,
                        targets=targets,
                    )
                elif pending is not None:
                    _render_pending_form(
                        db_path=database_path,
                        participant_id=participant_id,
                        items=items,
                        targets=targets,
                        pending=pending,
                    )

        memory_key = _key(participant_id, "manage_reflection")
        if st.session_state.get(memory_key):
            with st.expander("保存した振り返り", expanded=True):
                render_management(ReflectionMemory(database_path, participant_id), memory_key, compact=True)
                if st.button("閉じる", key=memory_key + "-close", type="tertiary"):
                    st.session_state.pop(memory_key, None)
                    st.rerun()
        elif active_reflection:
            offer_consent(ReflectionMemory(database_path, participant_id), _key(participant_id, "reflection-consent"))
        _render_target_finish(database_path, participant_id, targets, current_page)
        if drafts := st.session_state.get(suggestion_key):
            selected_drafts = st.multiselect("追加したい候補", drafts, format_func=lambda draft: draft.title)
            if st.button("選んだ候補を確認", key=f"{suggestion_key}_review", disabled=not selected_drafts):
                _open_guide_link(participant_id, GuideLink(CONTENTS_PAGE, "", "targets", tuple(selected_drafts)), current_page)
        if consult_key in st.session_state or suggestion_key in st.session_state:
            if retry := st.session_state.get(consult_retry_key):
                if st.button("同じ内容で相談を再試行", key=f"{consult_key}_retry"):
                    _content_request(db_path=database_path, participant_id=participant_id, message=retry,
                                     targets=targets, submission_id=uuid4().hex, limits=limits)
                    st.rerun()
            if st.button("学習内容の相談を閉じる", key=f"{consult_key}_close", type="tertiary"):
                st.session_state.pop(consult_key, None)
                st.session_state.pop(suggestion_key, None)
                st.session_state.pop(consult_retry_key, None)
                st.rerun()
        with st.container(key="manasuke-chat-composer", gap="xxsmall"):
            selected_group = st.session_state.get(_key(participant_id, "selected_group"))
            if selected_group is not None and selected_group not in _recording_groups(items):
                st.caption("選択した予定が変更されました。学習計画から選び直してください。")
            elif selected_group is not None and selected_group[0].study_target_id in targets:
                st.caption(f"選択中の予定（まとめて）　{_group_label(selected_group, targets[selected_group[0].study_target_id])}")
            elif selected is not None:
                st.caption(f"選択中の予定　{_task_label(selected, targets)}")
            else:
                st.empty()
            _render_command_menu(participant_id, input_chars)
            st.chat_input(
                "マナにメッセージを送る",
                key=_key(participant_id, "prompt"),
                max_chars=input_chars,
                on_submit=_queue_prompt,
                args=(participant_id,),
            )
        submission = st.session_state.pop(_key(participant_id, "submission"), None)
        if submission is not None:
            submission_id, prompt = submission
            _handle_text(
                db_path=database_path,
                participant_id=participant_id,
                text=prompt,
                plan_status=plan_status,
                items=items,
                targets=targets,
                limits=limits,
                submission_id=submission_id,
            )
            st.rerun()
