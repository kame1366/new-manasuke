import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from streamlit.testing.v1 import AppTest

from db.connection import connect, transaction
from domain.enums import (
    GoalType,
    Importance,
    PlanningTimeMode,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.models import AvailableTime, Goal, GoalRange, StudyTarget, StudyTargetRange
from domain.time_rules import JST, to_db_utc
from repositories.availability_repository import AvailabilityRepository
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from scripts.migrate import run_migrations
from services.remaining_study_service import RemainingStudyError, RemainingStudyService
from services.study_result_service import StudyResultService
from ui import chat
from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID

_NOW = datetime(2026, 12, 15, 14, 0, tzinfo=JST)
_USER = "companion-user"
_QUESTION = "今日、やりやすかったことはあった？"


def _seed(tmp_path, mode=PlanningTimeMode.DAILY_TARGET, *, past=False, empty=False):
    db = tmp_path / "companion.db"
    run_migrations(db)
    participants = ParticipantRepository(db)
    participants.create(_USER, _NOW - timedelta(days=3))
    participants.save_time_settings(
        participant_id=_USER,
        mode=mode,
        daily_target_minutes=60 if mode is PlanningTimeMode.DAILY_TARGET else None,
    )
    if mode is PlanningTimeMode.DETAILED:
        AvailabilityRepository(db).replace_available_times(
            _USER,
            [AvailableTime(day, 9 * 60, 21 * 60) for day in range(7)],
        )
    targets = StudyTargetRepository(db)
    math_id = targets.create(
        StudyTarget(
            id=0,
            participant_id=_USER,
            kind=StudyTargetKind.MATERIAL,
            title="数学ワーク",
            unit_type=UnitType.PAGE,
            next_position=12,
            estimated_minutes_per_unit=5,
            ranges=[StudyTargetRange(0, 12, 20)],
        )
    )
    english_id = targets.create(
        StudyTarget(
            id=0,
            participant_id=_USER,
            kind=StudyTargetKind.THEME,
            title="英作文",
        )
    )
    day_start = datetime.combine(_NOW.date() - timedelta(days=1), time.min, JST)
    with transaction(db) as conn:
        plan_id = conn.execute(
            """INSERT INTO plans (participant_id, version_no, created_at, effective_from,
                   horizon_end, source_planning_data_version, planning_time_mode, daily_target_minutes)
               VALUES (?, 1, ?, ?, ?, ?, ?, ?)""",
            (
                _USER,
                to_db_utc(day_start),
                to_db_utc(day_start),
                to_db_utc(day_start + timedelta(days=7)),
                participants.get_planning_data_version(_USER),
                mode.value,
                60 if mode == PlanningTimeMode.DAILY_TARGET else None,
            ),
        ).lastrowid
        if not empty:
            for sequence, (target_id, first, last, minutes) in enumerate(
                ((math_id, 12, 15, 20), (english_id, None, None, 15))
            ):
                day = _NOW.date() - timedelta(days=1) if past else _NOW.date()
                start = datetime.combine(day, time(12 + sequence, 0), JST)
                detailed = mode == PlanningTimeMode.DETAILED
                conn.execute(
                    """INSERT INTO plan_items (plan_id, study_target_id, start_at, end_at,
                           study_date, sequence_in_day, origin, planned_minutes, range_start, range_end, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'SYSTEM_GENERATED', ?, ?, ?, ?)""",
                    (
                        plan_id,
                        target_id,
                        to_db_utc(start) if detailed else None,
                        to_db_utc(start + timedelta(minutes=minutes))
                        if detailed
                        else None,
                        None if detailed else day.isoformat(),
                        None if detailed else sequence,
                        minutes,
                        first,
                        last,
                        to_db_utc(day_start),
                    ),
                )
    return db, plan_id, math_id


def _app(db, monkeypatch, clock=lambda: _NOW):
    monkeypatch.setattr(chat, "now_jst", clock)
    monkeypatch.setattr("domain.time_rules.now_jst", clock)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = _USER
    return app.run()


def _send(app, text):
    app.sidebar.chat_input[0].set_value(text).run()
    assert not app.exception


def _click(app, label):
    next(button for button in app.sidebar.button if button.label == label).click().run()
    assert not app.exception


def _buttons(app):
    return [button.label for button in app.sidebar.button]


def _messages(app):
    return [
        entry.value
        for message in app.sidebar.get("chat_message")
        for entry in message.markdown
    ]


def _items(db, plan_id):
    return PlanRepository(db).list_items(participant_id=_USER, plan_id=plan_id)


def test_each_completion_is_saved_and_only_the_last_offers_reflection(
    tmp_path, monkeypatch
):
    db, plan_id, _ = _seed(tmp_path)
    math_item, english_item = _items(db, plan_id)
    results = StudyResultRepository(db)
    clock = [_NOW]
    app = _app(db, monkeypatch, lambda: clock[0])

    _send(app, "/完了 数学ワーク")
    assert (
        results.get_by_plan_item(participant_id=_USER, plan_item_id=math_item.id).status
        is StudyResultStatus.COMPLETED
    )
    assert len(results.list_plan_results(participant_id=_USER, plan_id=plan_id)) == 1
    assert "振り返る" not in _buttons(app)

    clock[0] += timedelta(hours=5)
    _send(app, "/完了 英作文")
    assert (
        results.get_by_plan_item(
            participant_id=_USER, plan_item_id=english_item.id
        ).status
        is StudyResultStatus.COMPLETED
    )
    assert len(results.list_plan_results(participant_id=_USER, plan_id=plan_id)) == 2
    assert (
        _buttons(app).count("振り返る") == _buttons(app).count("今は振り返らない") == 1
    )

    app.switch_page("pages/03_today_and_results.py").run()
    assert "保存済みの実績" in [heading.value for heading in app.subheader]
    assert sum(caption.value.startswith("完了") for caption in app.caption) == 2
    assert "振り返る" in _buttons(app)
    _send(app, "今日はここまで")
    _send(app, "/完了 英作文")
    assert _buttons(app).count("振り返る") == 1
    assert sum("完了のスタンプ" in msg for msg in _messages(app)) == 2
    _click(app, "振り返る")
    assert _messages(app).count(_QUESTION) == 1
    _send(app, "最初に1問だけ解いたら始めやすかった")
    assert "「最初に1問だけ解いたら始めやすかった」" in _messages(app)[-1]
    assert _messages(app).count(_QUESTION) == 1
    assert len(results.list_plan_results(participant_id=_USER, plan_id=plan_id)) == 2
    with connect(db) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM study_results WHERE memo IS NOT NULL",
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_partial_save_then_move_only_the_remaining_pages(tmp_path, monkeypatch, mode):
    db, plan_id, math_id = _seed(tmp_path, mode)
    original = _items(db, plan_id)[0]
    GoalRepository(db).create(
        Goal(
            id=0,
            participant_id=_USER,
            study_target_id=math_id,
            goal_type=GoalType.TEST,
            title="数学の締切",
            deadline_at=datetime.combine(
                _NOW.date() + timedelta(days=3), time.min, JST
            ),
            importance=Importance.HIGH,
            ranges=[GoalRange(12, 15)],
            deadline_is_date_only=True,
        )
    )
    results = StudyResultRepository(db)
    app = _app(db, monkeypatch)

    _send(app, "/途中まで 数学ワーク 13ページまで")
    saved = results.get_by_plan_item(participant_id=_USER, plan_item_id=original.id)
    assert saved.actual_end_position == 13
    assert "残りはp.14〜15" in _messages(app)[-2]
    assert len(_items(db, plan_id)) == 2
    assert "振り返る" not in _buttons(app)
    _click(app, "残りを調整する")
    _click(app, "別の日に回す")
    proposal = _messages(app)[-1]
    assert "12/16" in proposal and "14〜15" in proposal and "締切" in proposal
    if mode is not PlanningTimeMode.DETAILED:
        assert "09:00" not in proposal
    assert len(_items(db, plan_id)) == 2
    _click(app, "反映する")

    items = _items(db, plan_id)
    remaining = items[-1]
    assert items[0] == original
    assert remaining.carried_from_plan_item_id == original.id
    assert (remaining.range_start, remaining.range_end) == (14, 15)
    assert (
        results.get_by_plan_item(participant_id=_USER, plan_item_id=original.id)
        == saved
    )
    if mode is PlanningTimeMode.DETAILED:
        assert remaining.start_at.astimezone(JST) == datetime(
            2026, 12, 16, 9, tzinfo=JST
        )
    else:
        assert remaining.study_date == _NOW.date() + timedelta(days=1)
        assert remaining.start_at is None
    _send(app, "反映する")
    assert _items(db, plan_id) == items


def test_declining_cancelling_and_a_stale_plan_keep_the_saved_result(
    tmp_path, monkeypatch
):
    db, plan_id, _ = _seed(tmp_path)
    original = _items(db, plan_id)[0]
    results = StudyResultRepository(db)
    app = _app(db, monkeypatch)

    _send(app, "/未着手 数学ワーク")
    _click(app, "残りを調整する")
    _click(app, "今は調整しない")
    assert len(_items(db, plan_id)) == 2
    assert (
        results.get_by_plan_item(participant_id=_USER, plan_item_id=original.id).status
        is StudyResultStatus.NOT_DONE
    )

    # Change and save a new record for the other target, then exercise cancellation and staleness.
    _send(app, "/未着手 英作文")
    _click(app, "残りを調整する")
    _click(app, "別の日に回す")
    _click(app, "キャンセル")
    _send(app, "反映する")
    assert len(_items(db, plan_id)) == 2

    _send(app, "/記録の訂正")
    record_id = _items(db, plan_id)[-1].id
    app.sidebar.selectbox[0].select(record_id).run()
    assert "残りを調整する" not in _buttons(app)
    service = RemainingStudyService(db)
    stale = service.propose(participant_id=_USER, item_id=original.id, now=_NOW)
    PlanRepository(db).clear_plans(participant_id=_USER, now=_NOW)
    with pytest.raises(RemainingStudyError):
        service.approve(participant_id=_USER, change=stale, now=_NOW)
    assert len(_items(db, plan_id)) == 2
    assert len(results.list_plan_results(participant_id=_USER, plan_id=plan_id)) == 2


def test_stale_and_duplicate_approvals_are_atomic(tmp_path):
    db, plan_id, _ = _seed(tmp_path)
    item = _items(db, plan_id)[0]
    StudyResultService(db_path=db).record(
        participant_id=_USER,
        plan_item_id=item.id,
        status=StudyResultStatus.PARTIAL,
        actual_end_position=13,
        now=_NOW,
    )
    service = RemainingStudyService(db)
    change = service.propose(participant_id=_USER, item_id=item.id, now=_NOW)
    barrier = Barrier(2)

    def approve():
        barrier.wait()
        try:
            service.approve(participant_id=_USER, change=change, now=_NOW)
        except RemainingStudyError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: approve(), range(2)))
    assert sorted(outcomes) == [False, True]
    assert len(_items(db, plan_id)) == 3


@pytest.mark.parametrize("empty,past", [(True, False), (False, True)])
def test_empty_day_and_past_reports_require_an_explicit_day_end(
    tmp_path, monkeypatch, empty, past
):
    db, plan_id, _ = _seed(tmp_path, past=past, empty=empty)
    app = _app(db, monkeypatch)
    if past:
        _send(app, "/完了 数学ワーク")
        _send(app, "/完了 英作文")
    before = StudyResultRepository(db).list_plan_results(
        participant_id=_USER, plan_id=plan_id
    )
    assert "振り返る" not in _buttons(app)
    _send(app, "今日はここまで")
    assert "振り返る" in _buttons(app)
    _click(app, "今は振り返らない")
    assert _QUESTION not in _messages(app)
    new_session = _app(db, monkeypatch)
    _send(new_session, "今日はここまで")
    assert "振り返る" not in _buttons(new_session)
    _send(new_session, "振り返りたい")
    assert _messages(new_session).count(_QUESTION) == 1
    _send(new_session, "何も思いつかない")
    assert "ここまでで大丈夫" in _messages(new_session)[-1]
    assert (
        StudyResultRepository(db).list_plan_results(
            participant_id=_USER, plan_id=plan_id
        )
        == before
    )


def test_daily_offer_is_atomic_and_resets_at_japan_midnight(tmp_path):
    db, plan_id, _ = _seed(tmp_path)
    results = StudyResultRepository(db)
    for item in _items(db, plan_id):
        StudyResultService(db_path=db).record(
            participant_id=_USER,
            plan_item_id=item.id,
            status=StudyResultStatus.COMPLETED,
            now=_NOW,
        )
    last = _items(db, plan_id)[-1]
    midnight = datetime(2026, 12, 16, 0, 0, tzinfo=JST)
    barrier = Barrier(2)

    def offer(item_id):
        barrier.wait()
        return results.claim_reflection_offer(
            participant_id=_USER,
            now=midnight - timedelta(seconds=1),
            completed_item_id=item_id,
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(offer, [last.id, None]))
    assert sorted(outcomes) == [False, True]
    assert not results.claim_reflection_offer(
        participant_id=_USER, now=midnight, completed_item_id=last.id
    )
    assert results.claim_reflection_offer(participant_id=_USER, now=midnight)


def test_failed_save_does_not_offer_anything_but_day_end_can_still_reflect(
    tmp_path, monkeypatch
):
    db, plan_id, _ = _seed(tmp_path)
    app = _app(db, monkeypatch)

    def offline(_text):
        raise RuntimeError("AI unavailable")

    def failed(*args, **kwargs):
        raise sqlite3.OperationalError("simulated save failure")

    monkeypatch.setattr(chat, "_respond_to_ai", offline)
    monkeypatch.setattr(StudyResultService, "record", failed)
    _send(app, "勉強のコツを教えて")
    assert "今は相談への返信ができない" in _messages(app)[-1]
    _send(app, "/完了 数学ワーク")
    assert "保存できなかった" in _messages(app)[-1]
    assert not any("完了のスタンプ" in msg for msg in _messages(app))
    assert "残りを調整する" not in _buttons(app) and "振り返る" not in _buttons(app)
    assert (
        StudyResultRepository(db).list_plan_results(
            participant_id=_USER, plan_id=plan_id
        )
        == {}
    )
    _send(app, "今日はここまで")
    _send(app, "振り返る")
    assert _messages(app)[-1] == _QUESTION
    _send(app, "なし")
    assert "ここまでで大丈夫" in _messages(app)[-1]


def test_continue_today_is_advice_and_a_split_requires_approval(tmp_path, monkeypatch):
    db, plan_id, _ = _seed(tmp_path, PlanningTimeMode.UNSPECIFIED)
    original = _items(db, plan_id)[0]
    app = _app(db, monkeypatch)
    _send(app, "/途中まで 数学ワーク 13ページまで")
    _send(app, "残りを調整する")
    _send(app, "今日もう少し進める")
    assert "今日の予定の中で" in _messages(app)[-1]
    assert len(_items(db, plan_id)) == 2

    _send(app, "残りを調整する")
    _send(app, "今日と別の日に分ける")
    _send(app, "14ページまで、残りは明日")
    assert "この内容を反映する？" in _messages(app)[-1]
    assert len(_items(db, plan_id)) == 2
    _send(app, "反映する")
    tasks = [
        item
        for item in _items(db, plan_id)
        if item.carried_from_plan_item_id == original.id
    ]
    assert [(task.study_date, task.range_start, task.range_end) for task in tasks] == [
        (_NOW.date(), 14, 14),
        (_NOW.date() + timedelta(days=1), 15, 15),
    ]

    _send(app, "/記録の訂正")
    app.sidebar.selectbox[0].select(original.id).run()
    app.sidebar.selectbox[1].select(StudyResultStatus.NOT_DONE).run()
    assert "進捗の訂正が保存されると" in " ".join(
        element.value for element in app.sidebar.caption
    )
    app.sidebar.checkbox[0].check().run()
    _click(app, "訂正を保存")
    assert "振り返る" not in _buttons(app)
    assert all(
        item.is_cancelled
        for item in _items(db, plan_id)
        if item.carried_from_plan_item_id == original.id
    )
    assert (
        StudyResultRepository(db)
        .get_by_plan_item(
            participant_id=_USER,
            plan_item_id=original.id,
        )
        .status
        is StudyResultStatus.NOT_DONE
    )


def test_explicit_preferred_time_is_used_with_existing_availability(
    tmp_path, monkeypatch
):
    db, plan_id, _ = _seed(tmp_path, PlanningTimeMode.DETAILED)
    app = _app(db, monkeypatch)
    _send(app, "/途中まで 数学ワーク 13ページまで 明後日18時以降ならできる")
    _click(app, "残りを調整する")
    _click(app, "別の日に回す")
    assert "12/17 18:00〜18:10" in _messages(app)[-1]
    _click(app, "反映する")
    task = _items(db, plan_id)[-1]
    assert task.start_at.astimezone(JST) == datetime(2026, 12, 17, 18, 0, tzinfo=JST)


def test_daily_move_preserves_material_order_and_does_not_go_past_deadline(tmp_path):
    db, plan_id, math_id = _seed(tmp_path)
    original = _items(db, plan_id)[0]
    tomorrow = _NOW.date() + timedelta(days=1)
    with transaction(db) as conn:
        next_item_id = conn.execute(
            """INSERT INTO plan_items (plan_id, study_target_id, study_date, sequence_in_day,
                   origin, planned_minutes, range_start, range_end, created_at)
               VALUES (?, ?, ?, 0, 'SYSTEM_GENERATED', 25, 16, 20, ?)""",
            (plan_id, math_id, tomorrow.isoformat(), to_db_utc(_NOW)),
        ).lastrowid
    GoalRepository(db).create(
        Goal(
            id=0,
            participant_id=_USER,
            study_target_id=math_id,
            goal_type=GoalType.TEST,
            title="締切",
            deadline_at=datetime.combine(tomorrow + timedelta(days=1), time.min, JST),
            importance=Importance.HIGH,
            ranges=[GoalRange(12, 20)],
            deadline_is_date_only=True,
        )
    )
    StudyResultService(db_path=db).record(
        participant_id=_USER,
        plan_item_id=original.id,
        status=StudyResultStatus.PARTIAL,
        actual_end_position=13,
        now=_NOW,
    )
    service = RemainingStudyService(db)
    with pytest.raises(RemainingStudyError, match="順番や締切"):
        service.propose(
            participant_id=_USER,
            item_id=original.id,
            destination=tomorrow + timedelta(days=1),
            now=_NOW,
        )
    change = service.propose(
        participant_id=_USER,
        item_id=original.id,
        destination=tomorrow,
        now=_NOW,
    )
    service.approve(participant_id=_USER, change=change, now=_NOW)
    tomorrow_items = [
        item for item in _items(db, plan_id) if item.study_date == tomorrow
    ]
    assert [
        (item.sequence_in_day, item.range_start, item.range_end)
        for item in tomorrow_items
    ] == [
        (0, 14, 15),
        (1, 16, 20),
    ]
    assert tomorrow_items[-1].id == next_item_id
