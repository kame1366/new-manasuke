from __future__ import annotations

import logging
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import streamlit as st
from openai import APIError, OpenAI

from config import ConfigurationError, get_settings
from domain.enums import StudyResultStatus, StudyTargetKind
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.time_rules import now_jst, to_jst
from planning.study_result_errors import (
    StudyResultAlreadyExistsError,
    StudyResultCorrectionLockedError,
)
from repositories.goal_repository import GoalRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from services.plan_version_status_service import (
    PlanVersionStatus,
    PlanVersionStatusService,
)
from services.remaining_study_service import remaining_work
from services.study_result_service import StudyResultService
from ui.chat_companion import ChatChoices, ChatCompanion, is_current_choice
from ui.chat_guide import QUESTION_EXAMPLE, GuideTopic, guide_reply, guide_topic
from ui.formatters import (
    format_plan_item_work,
    format_unit_type,
    scheduled_remainder_sources,
)

logger = logging.getLogger(__name__)

CHAT_STATE_PREFIX = "manasuke_chat_"

_STATUS_LABELS = {
    StudyResultStatus.COMPLETED: "完了",
    StudyResultStatus.PARTIAL: "途中まで",
    StudyResultStatus.NOT_DONE: "未着手",
}
_REPORT_COMMANDS = {f"/{label}": status for status, label in _STATUS_LABELS.items()}
_CORRECTION_COMMAND = "/記録の訂正"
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
    status: StudyResultStatus
    candidate_ids: tuple[int, ...] = ()
    preferred_id: int | None = None
    end_position: int | None = None
    text: str = ""


def _key(participant_id: str, suffix: str) -> str:
    return f"{CHAT_STATE_PREFIX}{participant_id}_{suffix}"


def select_chat_task(participant_id: str, item_id: int) -> None:
    st.session_state[_key(participant_id, "selected_item_id")] = item_id
    st.info(
        "右側のチャットで `/完了`、`/途中まで`、`/未着手` のいずれかを送ってください。"
        "このタスクが選択されます。"
    )


def _append_message(
    participant_id: str,
    role: str,
    content: str,
    choices: ChatChoices | None = None,
    *,
    completion_stamp: bool = False,
) -> None:
    history = st.session_state.setdefault(_key(participant_id, "history"), [])
    history.append(
        {
            "role": role,
            "content": content,
            "choices": choices,
            "completion_stamp": completion_stamp,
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
    target = targets.get(item.study_target_id)
    if target is None:
        return f"予定 {item.id}"
    if item.study_date is not None:
        date_label = item.study_date.strftime("%m/%d")
    else:
        assert item.start_at is not None
        date_label = to_jst(item.start_at).strftime("%m/%d %H:%M")
    return f"{date_label}｜{format_plan_item_work(item=item, target=target)}"


def _matches_for_text(
    text: str,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
) -> list[PlanItem]:
    normalized = text.casefold()
    matched = []
    for item in items:
        target = targets.get(item.study_target_id)
        if target is None or item.is_cancelled:
            continue
        label = format_plan_item_work(item=item, target=target).casefold()
        title = target.title.casefold()
        if title in normalized:
            matched.append((len(label) if label in normalized else len(title), item))
    best_match = max((length for length, _ in matched), default=0)
    return [item for length, item in matched if length == best_match]


def _requires_minutes(db_path: Path, participant_id: str, target: StudyTarget) -> bool:
    return target.kind == StudyTargetKind.THEME and any(
        goal.study_target_id == target.id and goal.target_minutes is not None
        for goal in GoalRepository(db_path).list_by_participant(participant_id)
    )


def _respond_to_ai(text: str) -> str:
    settings = get_settings()
    client = OpenAI(
        api_key=settings.openai_api_key,
        max_retries=settings.openai_max_retries,
        timeout=settings.openai_timeout_seconds,
    )
    response = client.responses.create(
        model=settings.openai_model,
        instructions=(
            "あなたはマナです。日本語で短く、学習者が自分で選べる"
            "具体的な提案を1〜2個返してください。断定や叱責は避け、"
            "ユーザーが学び方を選べるようにしてください。"
            "Manasukeの画面名・ボタン・操作手順は推測せず、アプリの操作について"
            "聞かれたら、見ている画面名を一つ聞いてください。"
        ),
        input=text,
        store=False,
    )
    answer = response.output_text.strip()
    if not answer:
        raise RuntimeError("AI returned an empty response")
    return answer


def _list_correction_options(
    db_path: Path,
    participant_id: str,
    targets: dict[int, StudyTarget],
) -> dict[int, str]:
    options = {}
    result_repository = StudyResultRepository(db_path)
    plan_repository = PlanRepository(db_path)
    for plan in plan_repository.list_by_participant(participant_id):
        for item in plan_repository.list_items(
            participant_id=participant_id,
            plan_id=plan.id,
        ):
            result = result_repository.get_by_plan_item(
                participant_id=participant_id,
                plan_item_id=item.id,
            )
            if result is not None:
                options[item.id] = (
                    f"{_task_label(item, targets)}｜{_STATUS_LABELS[result.status]}"
                )
    return options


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

    _append_message(
        participant_id,
        "assistant",
        _recorded_text(item, target, result),
        completion_stamp=result.status == StudyResultStatus.COMPLETED,
    )
    try:
        _companion(db_path, participant_id).after_record(
            item, target, result, now=now_jst(), text=text
        )
    except Exception:
        logger.exception(
            "The study result was saved but chat follow-up could not be shown"
        )
    return True


def _reply_already_recorded(participant_id: str) -> None:
    _append_message(
        participant_id,
        "assistant",
        "このタスクはすでに記録があるよ。修正するなら「/記録の訂正」を送ってね。",
    )


def _recorded_text(item: PlanItem, target: StudyTarget, result: StudyResult) -> str:
    work = format_plan_item_work(item=item, target=target)
    if result.status == StudyResultStatus.COMPLETED:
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
                f"{unit}{actual_end_position + 1}〜{item.range_end}だね。"
            )
        remainder = remaining_work(item, target, result)
        if remainder is not None:
            return f"{work}を途中までとして記録したよ。残りは{format_plan_item_work(item=remainder, target=target)}だね。"
        return f"{work}を途中までとして記録したよ。"
    return f"{work}を未着手として記録したよ。残りは{work}だね。"


def _handle_text(
    *,
    db_path: Path,
    participant_id: str,
    text: str,
    plan_status: PlanVersionStatus,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
) -> None:
    message = text.strip()
    if not message:
        return
    _append_message(participant_id, "user", message)
    pending_key = _key(participant_id, "pending_report")
    correction_key = _key(participant_id, "correcting")
    guide_key = _key(participant_id, "guide_topic")

    is_command = message.startswith("/")
    command, *arguments = message.split(maxsplit=1)
    report = (arguments[0] if arguments else "") if is_command else message
    candidates = _matches_for_text(report, items, targets)
    if is_command:
        action = _REPORT_COMMANDS.get(command)
    else:
        report = report.rstrip("。！! ")
        action = (
            next(
                (
                    status
                    for status, pattern in _REPORT_PATTERNS.items()
                    if pattern.search(report)
                ),
                None,
            )
            if candidates
            else None
        )

    companion = _companion(db_path, participant_id)
    pending_topic = None
    if st.session_state.get(correction_key):
        pending_topic = GuideTopic.CORRECT
    elif st.session_state.get(pending_key):
        pending_topic = GuideTopic.RECORD
    elif companion.has_adjustment():
        pending_topic = GuideTopic.ADJUSTMENT

    # A literal task title in a slash command may itself contain question words.
    explicit_target = is_command and action is not None and any(
        report in {
            targets[item.study_target_id].title,
            format_plan_item_work(item=item, target=targets[item.study_target_id]),
        }
        for item in candidates
    )
    now = now_jst()
    topic = (
        None
        if explicit_target
        else guide_topic(
            message,
            previous=st.session_state.get(guide_key),
            pending=pending_topic,
            would_report=action is not None,
            would_adjust=companion.may_read_destination(
                message, now=now, report=action is not None
            ),
        )
    )
    if topic is not None:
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
            )
        except (sqlite3.Error, ValueError):
            logger.exception("Could not load chat guide context")
            answer = "「学習設定」や「学習計画」で設定の状態を確認できるよ。いま開いている画面の名前を教えてくれる？"
        if topic not in {GuideTopic.INTENT, GuideTopic.UNKNOWN}:
            st.session_state[guide_key] = topic
        _append_message(participant_id, "assistant", answer)
        return
    st.session_state.pop(guide_key, None)

    if message in {_CORRECTION_COMMAND, "記録の訂正", "記録を訂正したい"}:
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

    if companion.handle_text(message, now=now, report=action is not None):
        return

    if is_command and action is None:
        _append_message(
            participant_id,
            "assistant",
            "そのコマンドは使えないよ。入力欄の上にある「コマンド」を確認してね。",
        )
        return

    if action is None:
        try:
            answer = _respond_to_ai(message)
        except (ConfigurationError, APIError, OSError, RuntimeError) as exc:
            logger.warning("Manasuke advice request failed (%s)", type(exc).__name__)
            answer = "今は相談への返信ができないみたい。実績は入力欄からコマンドで記録できるよ。"
        _append_message(participant_id, "assistant", answer)
        return

    st.session_state.pop(pending_key, None)
    st.session_state.pop(correction_key, None)
    position_match = (
        _POSITION_PATTERN.search(message)
        if action == StudyResultStatus.PARTIAL
        else None
    )
    position = int(position_match.group(1)) if position_match else None

    if len(candidates) != 1:
        preferred_id = (
            st.session_state.pop(_key(participant_id, "selected_item_id"), None)
            if is_command and not arguments
            else None
        )
        st.session_state[pending_key] = PendingReport(
            status=action,
            candidate_ids=tuple(item.id for item in candidates),
            preferred_id=preferred_id,
            end_position=position,
            text=message,
        )
        _append_message(
            participant_id, "assistant", "どのタスクを記録する？下の一覧から選んでね。"
        )
        return

    item = candidates[0]
    if StudyResultRepository(db_path).get_by_plan_item(
        participant_id=participant_id, plan_item_id=item.id
    ):
        _reply_already_recorded(participant_id)
        return

    target = targets[item.study_target_id]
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
        placeholder="タスクを選ぶ",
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
        position = st.number_input(
            "最後に完了した位置",
            min_value=minimum,
            max_value=maximum,
            value=proposed_position
            if proposed_position is not None and minimum <= proposed_position <= maximum
            else minimum,
            step=1,
            key=f"{key}_position",
        )
    if target.kind == StudyTargetKind.THEME:
        required = _requires_minutes(db_path, participant_id, target)
        if required or st.checkbox(
            "実際に取り組んだ時間も記録する",
            value=proposed_minutes is not None,
            key=f"{key}_include_minutes",
        ):
            minutes = st.number_input(
                "実際に取り組んだ時間（分）",
                min_value=0,
                value=proposed_minutes or 0,
                step=5,
                key=f"{key}_minutes",
            )
    return position, minutes, True


def _render_pending_form(
    *,
    db_path: Path,
    participant_id: str,
    items: list[PlanItem],
    targets: dict[int, StudyTarget],
    pending: PendingReport,
) -> None:
    result_repository = StudyResultRepository(db_path)
    candidates = {
        item.id: item
        for item in items
        if not item.is_cancelled
        and item.study_target_id in targets
        and (not pending.candidate_ids or item.id in pending.candidate_ids)
        and result_repository.get_by_plan_item(
            participant_id=participant_id, plan_item_id=item.id
        )
        is None
    }
    if not candidates:
        st.info("記録できる学習タスクがありません。")
        return

    key = _key(participant_id, f"record_{pending.status.value}")
    item_id = _select_task(
        f"「{_STATUS_LABELS[pending.status]}」として記録するタスク",
        {item.id: _task_label(item, targets) for item in candidates.values()},
        key=f"{key}_task",
        preferred_id=pending.preferred_id,
    )
    if item_id is None:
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
        st.info("訂正できる保存済みの記録がありません。")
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
        st.warning("訂正対象の記録や学習タスクが見つかりません。")
        return
    target = targets[item.study_target_id]
    statuses = list(_STATUS_LABELS)
    status = st.selectbox(
        "訂正後の結果",
        statuses,
        format_func=_STATUS_LABELS.__getitem__,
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
        )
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


def render_chat(
    *,
    participant_id: str,
    db_path: str | Path,
) -> None:
    database_path = Path(db_path)
    plan_status, items, targets = _plan_data(database_path, participant_id)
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

        .st-key-manasuke-chat-actions {
            max-height: min(23rem, 45dvh);
            overflow-y: auto;
        }

        [data-testid="stSidebar"] [data-testid="stChatInputTextArea"]:placeholder-shown {
            height: auto;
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

        @media (min-width: 769px) {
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
    with st.sidebar:
        st.markdown("#### マナ")
        st.caption(f"使い方の質問例「{QUESTION_EXAMPLE}」")
        chosen_action = None
        history = st.session_state.setdefault(
            _key(participant_id, "history"),
            [{"role": "assistant", "content": "学習の相談や実績の記録を手伝うよ。"}],
        )
        # Streamlit enables autoscroll for pixel heights. The sidebar CSS flexes this container.
        with st.container(
            key="manasuke-chat-history", height=240, autoscroll=True, border=False
        ):
            for message in history:
                is_mana = message["role"] == "assistant"
                with st.chat_message(
                    "マナ" if is_mana else message["role"],
                    avatar="/app/static/mana-avatar.png" if is_mana else None,
                ):
                    st.write(message["content"])
                    if message.get("completion_stamp"):
                        st.html(
                            '<img src="./app/static/mana-complete.png" '
                            'alt="マナの完了スタンプ" width="144" '
                            'style="max-width: 100%; height: auto;">'
                        )
                    choices = message.get("choices")
                    if choices is not None and is_current_choice(participant_id, choices):
                        with st.container(horizontal=True, gap="xxsmall"):
                            for label in choices.labels:
                                if st.button(
                                    label,
                                    key=f"chat-choice-{choices.token}-{label}",
                                    type="tertiary",
                                ):
                                    chosen_action = label

        if chosen_action is not None:
            _handle_text(
                db_path=database_path,
                participant_id=participant_id,
                text=chosen_action,
                plan_status=plan_status,
                items=items,
                targets=targets,
            )
            st.rerun()

        pending_key = _key(participant_id, "pending_report")
        correction_key = _key(participant_id, "correcting")
        pending = st.session_state.get(pending_key)
        correcting = st.session_state.get(correction_key)
        if pending is not None or correcting:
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

        with st.container(gap="xxsmall"):
            with st.popover(
                "コマンド", type="tertiary", icon=":material/help_outline:"
            ):
                st.caption("入力欄にコマンドを入力して送信します。")
                st.markdown(
                    "- `/完了`　予定を完了として記録\n"
                    "- `/途中まで`　途中までの進捗を記録\n"
                    "- `/未着手`　取り組めなかった予定を記録\n"
                    "- `/記録の訂正`　保存済みの実績を訂正"
                )
                st.caption(
                    "教材名と進捗も一緒に入力できます。例 /途中まで 数学問題集 15ページまで"
                )
                st.caption("「今日はここまで」「振り返る」も入力できます。")
            prompt = st.chat_input(
                "使い方・学習の相談や実績を入力",
                key=_key(participant_id, "prompt"),
                max_chars=2000,
            )
        if isinstance(prompt, str) and prompt.strip():
            _handle_text(
                db_path=database_path,
                participant_id=participant_id,
                text=prompt,
                plan_status=plan_status,
                items=items,
                targets=targets,
            )
            st.rerun()
