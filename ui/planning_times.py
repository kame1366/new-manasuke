from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time
from html import escape
from pathlib import Path

import streamlit as st

from domain.enums import PlanningTimeMode, StudyTargetKind
from domain.models import LearningPolicy, ParticipantTimeSettings, StudyTarget
from domain.time_rules import JST, now_jst, to_jst
from repositories.availability_repository import (
    AvailabilityConflictError,
    AvailabilityRecordNotFoundError,
    AvailabilityRepository,
    DatedAvailabilityRecord,
    EventKind,
)
from repositories.learning_policy_repository import LearningPolicyRepository
from repositories.participant_repository import TimeSettingsConflictError
from repositories.study_target_repository import StudyTargetRepository
from services.planning_time_settings_service import (
    DatedAvailabilityChange,
    PlanningTimeSettingsService,
)
from services.study_target_settings_service import (
    StudyTargetSettingsConflictError,
    StudyTargetSettingsService,
)
from ui.formatters import format_datetime
from ui.learning_editor import (
    CONFLICT_MESSAGE,
    DRAFT_NOTICE,
    close_editor,
    editor_prefix,
    finish_save,
    mark_draft,
    save_actions,
)
from ui.navigation import PLAN_PAGE
from ui.readiness import (
    TIME_MODE_EXAMPLES,
    TIME_MODE_LABELS,
    WEEKDAY_TARGET_LABEL,
    WEEKEND_TARGET_LABEL,
    WEEKLY_TIME_LABEL,
)

logger = logging.getLogger(__name__)
WEEKDAYS = tuple(f"{day}曜日" for day in "月火水木金土日")
START_TIMES = tuple(
    f"{minute // 60:02d}:{minute % 60:02d}" for minute in range(0, 1440, 5)
)
EVENT_LABELS: dict[EventKind, str] = {
    "extra": "勉強できる時間を追加",
    "busy": "勉強できない時間",
}
UNIT_LABELS = {
    "PAGE": "ページ",
    "PROBLEM": "問",
    "WORD": "単語",
    "SECTION": "セクション",
    "OTHER": "項目",
}


def clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


@dataclass
class Slot:
    key: int
    start: str | None = None
    end: str | None = None


@dataclass
class DatedSlot:
    key: int
    kind: EventKind | None = None
    start_day: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    end_day: date | None = None
    note: str = ""
    original: DatedAvailabilityRecord | None = None
    original_kind: EventKind | None = None
    deleted: bool = False
    overnight: bool = False

    def change(self) -> DatedAvailabilityChange | None:
        if self.deleted:
            if self.original and self.original_kind:
                return DatedAvailabilityChange(
                    self.original_kind, self.original, delete=True
                )
            return None
        if (
            self.kind is None
            or self.start_day is None
            or self.start_time is None
            or self.end_time is None
        ):
            raise ValueError("その日だけの変更の日付・種類・時刻を入力してください。")
        if self.overnight and self.end_day is None:
            raise ValueError("日付をまたぐ変更の終了日を選んでください。")
        start = datetime.combine(self.start_day, self.start_time, tzinfo=JST)
        end = datetime.combine(
            self.end_day or self.start_day, self.end_time, tzinfo=JST
        )
        if end <= start:
            raise ValueError(
                "その日だけの変更の終了時刻を開始時刻より後にしてください。"
            )
        record = DatedAvailabilityRecord(
            self.original.id if self.original else 0,
            start,
            end,
            self.note.strip() or None,
        )
        return (
            DatedAvailabilityChange(self.kind, record)
            if record != self.original
            else None
        )


@dataclass
class TimeDraft:
    version: int
    settings: ParticipantTimeSettings
    weekly: list[list[Slot]] = field(default_factory=lambda: [[] for _ in WEEKDAYS])
    original_weekly: list[list[tuple[str | None, str | None]]] = field(
        default_factory=list
    )
    dated: list[DatedSlot] = field(default_factory=list)
    index: int = 0
    edit_day: int | None = None
    edit_event: int | None = None

    def new_key(self) -> int:
        self.index += 1
        return self.index

    def weekly_values(self) -> list[list[tuple[str | None, str | None]]]:
        return [[(slot.start, slot.end) for slot in slots] for slots in self.weekly]

    @classmethod
    def load(
        cls,
        repo: AvailabilityRepository,
        participant_id: str,
        settings: ParticipantTimeSettings,
        version: int,
    ) -> TimeDraft:
        draft = cls(version, settings)
        for slot in repo.list_available_times(participant_id):
            draft.weekly[slot.weekday].append(
                Slot(
                    draft.new_key(),
                    clock(slot.start_minute_of_day),
                    clock(slot.end_minute_of_day),
                )
            )
        draft.original_weekly = draft.weekly_values()
        for kind in EVENT_LABELS:
            for record in repo.list_dated_events(
                participant_id=participant_id, kind=kind
            ):
                start, end = to_jst(record.start_at), to_jst(record.end_at)
                draft.dated.append(
                    DatedSlot(
                        draft.new_key(),
                        kind,
                        start.date(),
                        start.time(),
                        end.time(),
                        end.date() if start.date() != end.date() else None,
                        record.note or "",
                        record,
                        kind,
                        overnight=start.date() != end.date(),
                    )
                )
        return draft


def render_weekly(draft: TimeDraft, key: str) -> None:
    st.subheader(WEEKLY_TIME_LABEL)
    for day, slots in enumerate(draft.weekly):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown(f"**{WEEKDAYS[day]}**", width="content")
            st.caption(
                "、".join(f"{slot.start or '…'}〜{slot.end or '…'}" for slot in slots)
                or "時間帯なし",
                width="content",
            )
            if st.button(
                "編集",
                key=f"{key}edit-day-{day}",
                help=f"{WEEKDAYS[day]}を編集",
                type="tertiary",
            ):
                draft.edit_day = day
                draft.edit_event = None
                st.rerun()
        if draft.edit_day != day:
            continue
        # Keep the delete button's accessible name while displaying its icon.
        st.html("""
            <style>
            [class*="st-key-weekly-slot-row-"] button [data-testid="stMarkdownContainer"] {
                position: absolute;
                width: 1px;
                height: 1px;
                overflow: hidden;
                clip-path: inset(50%);
                white-space: nowrap;
            }
            </style>
        """)
        with st.container(border=True):
            for position, slot in enumerate(slots, start=1):
                slot_key = f"{key}slot-{slot.key}-"
                start_options = sorted(
                    set(START_TIMES) | ({slot.start} if slot.start else set())
                )
                end_options = sorted(
                    {*START_TIMES, "24:00"} | ({slot.end} if slot.end else set())
                )
                with st.container(
                    key=f"weekly-slot-row-{slot.key}", horizontal=True, wrap=False,
                    vertical_alignment="bottom", gap="xsmall",
                ):
                    slot.start = st.selectbox(
                        "開始時刻",
                        start_options,
                        index=start_options.index(slot.start) if slot.start else None,
                        key=f"{slot_key}start",
                        placeholder="選ぶ",
                    )
                    slot.end = st.selectbox(
                        "終了時刻",
                        end_options,
                        index=end_options.index(slot.end) if slot.end else None,
                        key=f"{slot_key}end",
                        placeholder="選ぶ",
                    )
                    if st.button(
                        f"{WEEKDAYS[day]}の{position}番目の時間帯を削除",
                        key=f"{slot_key}delete", type="tertiary",
                        icon=":material/delete_outline:", help="この時間帯を削除",
                        width=44,
                    ):
                        slots.remove(slot)
                        st.rerun()
            if st.button(
                "時間帯を追加", key=f"{key}add-slot-{day}", icon=":material/add:"
            ):
                slots.append(Slot(draft.new_key()))
                st.rerun()
            if slots and all(slot.start and slot.end for slot in slots):
                with st.expander("同じ時間帯を他の曜日にも設定"):
                    destinations = st.multiselect(
                        "上書きする曜日",
                        [d for d in range(7) if d != day],
                        format_func=WEEKDAYS.__getitem__,
                        key=f"{key}copy-days-{day}",
                    )
                    if st.button(
                        "選んだ曜日にコピー",
                        key=f"{key}copy-{day}",
                        disabled=not destinations,
                    ):
                        for dest in destinations:
                            draft.weekly[dest] = [
                                Slot(draft.new_key(), slot.start, slot.end)
                                for slot in slots
                            ]
                        st.rerun()
            if st.button(
                "曜日の編集を閉じる", key=f"{key}close-day-{day}", type="tertiary"
            ):
                draft.edit_day = None
                st.rerun()


def render_dated(draft: TimeDraft, key: str) -> None:
    st.subheader("その日だけの変更")
    past = []
    now = now_jst()
    for event in draft.dated:
        if event.deleted:
            continue
        if (
            event.original
            and event.original.end_at <= now
            and draft.edit_event != event.key
        ):
            past.append(event)
        else:
            render_dated_row(draft, event, key)
    if past:
        with st.expander("過去の変更"):
            for event in past:
                render_dated_row(draft, event, key)
    if st.button(
        "その日だけの変更を追加", icon=":material/add:", key=f"{key}add-event"
    ):
        event = DatedSlot(draft.new_key())
        draft.dated.append(event)
        draft.edit_event = event.key
        draft.edit_day = None
        st.rerun()


def render_dated_row(draft: TimeDraft, event: DatedSlot, key: str) -> None:
    event_key = f"{key}event-{event.key}-"
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if event.kind and event.start_day and event.start_time and event.end_time:
            ending = event.end_time.strftime("%H:%M")
            if event.end_day is not None:
                ending = f"{event.end_day:%m/%d} {ending}"
            label = f"{event.start_day:%m/%d} {event.start_time:%H:%M}〜{ending} · {EVENT_LABELS[event.kind]}"
        else:
            label = "入力途中の変更"
        st.markdown(label, width="content")
        if draft.edit_event != event.key and st.button(
            "編集", key=f"{event_key}edit", type="tertiary"
        ):
            draft.edit_day = None
            draft.edit_event = event.key
            st.rerun()
    if draft.edit_event != event.key:
        return
    with st.container(border=True):
        event.kind = st.radio(
            "時間の変更",
            list(EVENT_LABELS),
            index=list(EVENT_LABELS).index(event.kind) if event.kind else None,
            disabled=event.original is not None,
            format_func=EVENT_LABELS.__getitem__,
            key=f"{event_key}kind",
        )
        event.start_day = st.date_input(
            "日付", value=event.start_day, key=f"{event_key}date"
        )
        left, right = st.columns(2)
        event.start_time = left.time_input(
            "開始時刻", value=event.start_time, step=300, key=f"{event_key}start"
        )
        event.end_time = right.time_input(
            "終了時刻", value=event.end_time, step=300, key=f"{event_key}end"
        )
        event.overnight = st.checkbox(
            "日付をまたぐ",
            value=event.overnight,
            key=f"{event_key}overnight",
            persist_state="session",
        )
        if event.overnight:
            event.end_day = st.date_input(
                "終了日",
                value=event.end_day,
                key=f"{event_key}end-date",
                persist_state="session",
            )
        else:
            event.end_day = None
        event.note = st.text_input(
            "メモ（任意）", value=event.note, max_chars=500, key=f"{event_key}note"
        )
        with st.container(horizontal=True, gap="small"):
            if st.button("削除", key=f"{event_key}delete", type="tertiary"):
                event.deleted = True
                draft.edit_event = None
                st.rerun()
            if st.button("閉じる", key=f"{event_key}close", type="tertiary"):
                draft.edit_event = None
                st.rerun()


def render_time_editor(
    db_path: Path,
    participant_id: str,
    settings: ParticipantTimeSettings,
    version: int,
    *,
    setup: bool,
    can_review: bool,
) -> None:
    key = editor_prefix(participant_id, "time")
    draft_key = f"{key}draft"
    st.subheader("勉強できる時間")
    try:
        if draft_key not in st.session_state:
            st.session_state[draft_key] = TimeDraft.load(
                AvailabilityRepository(db_path), participant_id, settings, version
            )
        draft: TimeDraft = st.session_state[draft_key]
    except Exception:
        logger.exception("Could not load the time editor")
        st.error("時間設定を読み込めませんでした。ページを再読み込みしてください。")
        return
    stale = draft.version != version
    if stale:
        st.warning(CONFLICT_MESSAGE)

    options = list(TIME_MODE_LABELS)
    mode = st.radio(
        "どのような計画を作りますか？",
        options,
        format_func=TIME_MODE_LABELS.__getitem__,
        key=f"{key}mode",
        persist_state="session",
        index=options.index(draft.settings.mode) if draft.settings.mode else None,
        captions=[
            f"{action} · 例 {example}"
            for action, example in TIME_MODE_EXAMPLES.values()
        ],
    )
    weekday = weekend = None
    if mode == PlanningTimeMode.DAILY_TARGET:
        left, right = st.columns(2)
        weekday = left.number_input(
            WEEKDAY_TARGET_LABEL,
            min_value=5,
            step=5,
            key=f"{key}weekday",
            persist_state="session",
            value=draft.settings.daily_target_minutes,
            placeholder="例 60",
        )
        weekend = right.number_input(
            WEEKEND_TARGET_LABEL,
            min_value=5,
            step=5,
            key=f"{key}weekend",
            persist_state="session",
            value=draft.settings.weekend_target_minutes
            or draft.settings.daily_target_minutes,
            placeholder="例 120",
        )
    elif mode == PlanningTimeMode.DETAILED:
        render_weekly(draft, key)
        render_dated(draft, key)

    if stale:
        if st.button("変更を破棄して最新の時間設定を開く", key=f"{key}reload"):
            close_editor(key)
            st.session_state[f"{key}open"] = True
            st.rerun()
        if st.button("キャンセル（変更を破棄）", key=f"{key}cancel"):
            close_editor(key)
            st.rerun()
        return
    weekly_changed = draft.weekly_values() != draft.original_weekly
    dated_changed = False
    for event in draft.dated:
        try:
            dated_changed |= event.change() is not None
        except ValueError:
            dated_changed = True
    changed = (
        mode != draft.settings.mode
        or (
            mode == PlanningTimeMode.DAILY_TARGET
            and (weekday, weekend)
            != (
                draft.settings.daily_target_minutes,
                draft.settings.weekend_target_minutes
                or draft.settings.daily_target_minutes,
            )
        )
        or (mode == PlanningTimeMode.DETAILED and (weekly_changed or dated_changed))
    )
    mark_draft(key, changed or weekly_changed or dated_changed)
    action = save_actions(
        key=key,
        can_review=can_review and changed,
        save_label="保存して計画の作成へ" if setup else "変更を保存",
    )
    if action is None:
        st.caption(DRAFT_NOTICE)
        return
    if action == "cancel" or (not changed and mode is not None):
        close_editor(key)
        st.rerun()
    try:
        if mode is None:
            raise ValueError("計画の作り方を選んでください。")
        if mode == PlanningTimeMode.DAILY_TARGET and (
            weekday is None or weekend is None
        ):
            raise ValueError("平日と休日の勉強時間を、5分単位で入力してください。")
        if any(minutes is not None and minutes % 5 for minutes in (weekday, weekend)):
            raise ValueError("勉強時間は5分単位で入力してください。")
        weekly = None
        dated = []
        if mode == PlanningTimeMode.DETAILED:
            if weekly_changed:
                weekly = {}
                for day, slots in enumerate(draft.weekly):
                    if any(slot.start is None or slot.end is None for slot in slots):
                        raise ValueError(
                            f"{WEEKDAYS[day]}の開始時刻と終了時刻を選んでください。"
                        )
                    weekly[day] = [
                        (slot.start, slot.end)
                        for slot in slots
                        if slot.start is not None and slot.end is not None
                    ]
            dated = [
                change
                for event in draft.dated
                if (change := event.change()) is not None
            ]
        PlanningTimeSettingsService(db_path).save(
            participant_id=participant_id,
            expected_version=draft.version,
            mode=mode,
            weekday_minutes=weekday,
            weekend_minutes=weekend,
            weekly_slots=weekly,
            dated_changes=dated,
        )
    except (
        TimeSettingsConflictError,
        AvailabilityConflictError,
        AvailabilityRecordNotFoundError,
    ):
        st.error(CONFLICT_MESSAGE)
    except ValueError as exc:
        st.error(f"変更を保存できませんでした。{exc}")
    except Exception:
        logger.exception("Could not save planning time settings")
        st.error("変更を保存できませんでした。時間をおいてもう一度お試しください。")
    else:
        finish_save(
            participant_id,
            key,
            action=action,
            current_page=PLAN_PAGE,
            message="変更を保存しました",
        )


def render_time_summary(
    db_path: Path,
    participant_id: str,
    settings: ParticipantTimeSettings,
    version: int,
    *,
    has_ranges: bool,
) -> None:
    key = editor_prefix(participant_id, "time")
    with st.container(border=True, gap="small"):
        with st.container(
            horizontal=True,
            horizontal_alignment="distribute",
            vertical_alignment="center",
            gap="small",
        ):
            st.subheader("勉強できる時間", width="content")
            if st.button(
                "変更" if settings.mode else "時間設定方法を選ぶ", key=f"{key}change"
            ):
                st.session_state[f"{key}open"] = True
                st.rerun()
        if settings.mode is not None:
            st.write(TIME_MODE_LABELS[settings.mode])
        if settings.mode == PlanningTimeMode.DAILY_TARGET:
            st.caption(
                f"平日 {settings.daily_target_minutes}分 · 休日 {settings.weekend_target_minutes or settings.daily_target_minutes}分"
            )
        elif settings.mode == PlanningTimeMode.DETAILED:
            repo = AvailabilityRepository(db_path)
            weekly = repo.list_available_times(participant_id)
            now = now_jst()
            events = [
                (e, kind)
                for kind in EVENT_LABELS
                for e in repo.list_dated_events(
                    participant_id=participant_id, kind=kind
                )
                if e.end_at > now
            ]
            with st.expander(
                f"時間帯 {len(weekly)}件 · その日だけの変更 {len(events)}件"
            ):
                for day in range(7):
                    if slots := [slot for slot in weekly if slot.weekday == day]:
                        st.caption(
                            f"{WEEKDAYS[day]}　"
                            + "、".join(
                                f"{clock(slot.start_minute_of_day)}〜{clock(slot.end_minute_of_day)}"
                                for slot in slots
                            )
                        )
                for event, kind in sorted(events, key=lambda row: row[0].start_at):
                    st.caption(
                        f"{format_datetime(event.start_at)}〜{format_datetime(event.end_at)} · {EVENT_LABELS[kind]}"
                    )
        if has_ranges and st.button("教材ごとの所要時間", key=f"{key}advanced", type="tertiary"):
            estimate_key = editor_prefix(participant_id, "estimate")
            st.session_state.setdefault(f"{estimate_key}selection", (None, version))
            st.session_state[f"{estimate_key}open"] = True
            st.rerun()


def render_estimates(
    db_path: Path,
    participant_id: str,
    selection: tuple[int | None, int],
    version: int,
    *,
    can_review: bool,
) -> None:
    key = editor_prefix(participant_id, "estimate")
    selected_id, expected_version = selection
    materials = [
        t
        for t in StudyTargetRepository(db_path).list_active_by_participant(
            participant_id
        )
        if t.kind == StudyTargetKind.MATERIAL
    ]
    st.subheader("教材ごとの所要時間")
    target = next((t for t in materials if t.id == selected_id), None)
    if target is None:
        if not materials:
            st.info("範囲を指定した学習内容はありません。")
        for material in materials:
            with st.container(
                border=True,
                horizontal=True,
                horizontal_alignment="distribute",
                vertical_alignment="center",
            ):
                st.html(
                    f'<strong style="overflow-wrap:anywhere">{escape(material.title)}</strong>',
                    width="content",
                )
                st.caption(estimate_summary(material), width="content")
                if st.button(
                    "変更",
                    key=f"{key}estimate-{material.id}",
                    help=f"{material.title}の所要時間を変更",
                ):
                    st.session_state[f"{key}selection"] = (material.id, version)
                    st.rerun()
        if st.button("学習計画に戻る", key=f"{key}return"):
            close_editor(key)
            st.rerun()
        return
    st.html(f'<strong style="overflow-wrap:anywhere">{escape(target.title)}</strong>')
    st.caption(estimate_summary(target))
    auto = st.radio(
        "所要時間の設定",
        [True, False],
        index=0 if target.use_auto_estimate else 1,
        format_func=lambda value: "自動で見積もる" if value else "自分で指定する",
        key=f"{key}auto",
        persist_state="session",
        help="記録された時間と進んだ範囲から見積もります。使える記録がなければ共通の目安で計画します。",
    )
    estimate = None
    if not auto:
        unit = UNIT_LABELS[target.unit_type.value] if target.unit_type else "単位"
        estimate = st.number_input(
            f"1{unit}あたりの所要時間（分）",
            min_value=0.01,
            step=0.1,
            format="%.2f",
            value=None
            if target.use_auto_estimate
            else target.estimated_minutes_per_unit,
            key=f"{key}minutes",
            persist_state="session",
            placeholder="例 3.0",
        )
    if expected_version != version:
        st.warning(CONFLICT_MESSAGE)
        if st.button("最新の所要時間を開く", key=f"{key}reload"):
            close_editor(key)
            st.session_state[f"{key}selection"] = (target.id, version)
            st.session_state[f"{key}open"] = True
            st.rerun()
        return
    changed = auto != target.use_auto_estimate or (
        not auto and estimate != target.estimated_minutes_per_unit
    )
    mark_draft(key, changed)
    action = save_actions(key=key, can_review=can_review and changed)
    if action == "cancel" or (action is not None and not changed):
        close_editor(key)
        st.session_state[f"{key}selection"] = (None, version)
        st.session_state[f"{key}open"] = True
        st.rerun()
    if action is None:
        st.caption(DRAFT_NOTICE)
        return
    try:
        if not auto and estimate is None:
            raise ValueError("1単位あたりの所要時間を入力してください。")
        policy = LearningPolicyRepository(db_path).get_by_study_target(
            participant_id, target.id
        )
        StudyTargetSettingsService(db_path).update_settings(
            participant_id=participant_id,
            study_target_id=target.id,
            title=target.title,
            note=target.note,
            deadline_date=target.deadline_date,
            estimated_minutes_per_unit=estimate,
            policy=policy or LearningPolicy.default_for_target(target),
            expected_version=expected_version,
            use_auto_estimate=auto,
        )
    except StudyTargetSettingsConflictError:
        st.error(CONFLICT_MESSAGE)
    except ValueError as exc:
        st.error(f"変更を保存できませんでした。{exc}")
    except Exception:
        logger.exception("Could not save a study duration estimate")
        st.error("変更を保存できませんでした。時間をおいてもう一度お試しください。")
    else:
        finish_save(
            participant_id,
            key,
            action=action,
            current_page=PLAN_PAGE,
            message="変更を保存しました",
        )


def estimate_summary(target: StudyTarget) -> str:
    mode = "自動見積もり" if target.use_auto_estimate else "保存済み"
    unit = UNIT_LABELS[target.unit_type.value] if target.unit_type else "単位"
    return (
        f"{mode} · 1{unit}あたり {target.estimated_minutes_per_unit:.2f}分"
        if target.estimated_minutes_per_unit
        else mode
    )
