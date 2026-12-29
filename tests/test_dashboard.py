import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from domain.enums import (
    PlanItemOrigin,
    PlanningTimeMode,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.models import (
    AvailableTime,
    ExtraAvailableTime,
    StudyTarget,
    StudyTargetRange,
)
from domain.time_rules import JST, now_jst, to_db_utc
from repositories.goal_repository import GoalRepository
from repositories.participant_repository import ParticipantRepository
from repositories.plan_repository import PlanRepository
from repositories.study_result_repository import StudyResultRepository
from repositories.study_target_repository import StudyTargetRepository
from scripts.migrate import run_migrations
from services.study_target_archive_service import StudyTargetArchiveService
from ui.readiness import has_available_time
from ui.session import SESSION_AUTHENTICATED, SESSION_PARTICIPANT_ID


def test_dated_extra_availability_counts_until_it_ends():
    now = datetime(2026, 12, 9, 12, 0, tzinfo=JST)
    assert has_available_time(
        [],
        [
            ExtraAvailableTime(
                start_at=datetime(2026, 12, 10, 18, 0, tzinfo=JST),
                end_at=datetime(2026, 12, 10, 19, 0, tzinfo=JST),
            )
        ],
        now=now,
    )
    assert not has_available_time(
        [],
        [
            ExtraAvailableTime(
                start_at=datetime(2026, 12, 8, 18, 0, tzinfo=JST),
                end_at=datetime(2026, 12, 8, 19, 0, tzinfo=JST),
            )
        ],
        now=now,
    )


def test_weekly_availability_counts_when_no_dated_adjustment_exists():
    assert has_available_time(
        [AvailableTime(weekday=0, start_minute_of_day=1080, end_minute_of_day=1140)],
        [],
        now=datetime(2026, 12, 9, 12, 0, tzinfo=JST),
    )


def test_first_use_home_opens_the_regular_content_list(monkeypatch, tmp_path):
    db_path = tmp_path / "dashboard.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    app = _learning_app(monkeypatch, db_path, participant_id, "app.py")
    assert app.button(key="dashboard-setup-plan").label == "学習計画を作る"
    assert app.button(key="dashboard-reflection").proto.type == "secondary"
    app.button(key="dashboard-setup-plan").click().run()
    assert not app.exception
    assert app.title[-1].value == "学習内容"
    assert app.button(key="contents-empty-add").label == "学習内容を追加"
    assert not app.main.number_input


def test_home_hides_quick_links_below_today_summary(
    monkeypatch,
    tmp_path,
    theme_target,
):
    db_path = tmp_path / "dashboard-plan.db"
    run_migrations(db_path)
    participant_id = theme_target.participant_id
    ParticipantRepository(db_path).create(participant_id, now_jst())
    StudyTargetRepository(db_path).create(theme_target)

    _insert_active_plan(db_path, participant_id)

    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "app.py"
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    assert not app.exception
    assert "今日の予定" in {heading.value for heading in app.subheader}
    reflection = app.main.button(key="dashboard-reflection")
    support = app.main.button(key="dashboard-mana-support")
    assert (reflection.label, support.label) == ("今日を振り返る", "マナに相談する")
    assert reflection.proto.type == support.proto.type == "secondary"
    button_labels = {button.label for button in app.button}
    assert "今日の学習を確認する" not in button_labels
    assert "学習設定を変更する" not in button_labels
    assert not any(
        element.label == "7日間の学習計画を見る"
        for element in app.get("page_link")
    )


@pytest.mark.parametrize("clear_plan", [False, True])
def test_home_keeps_the_plan_until_it_is_cleared_after_the_last_target_is_archived(
    monkeypatch,
    tmp_path,
    theme_target,
    clear_plan,
):
    db_path = tmp_path / "dashboard-reset.db"
    run_migrations(db_path)
    participant_id = theme_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(participant_id, now_jst())
    target_id = StudyTargetRepository(db_path).create(theme_target)
    _insert_active_plan(db_path, participant_id)
    plans = PlanRepository(db_path)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    assert "今日の予定" in {heading.value for heading in app.subheader}

    if clear_plan:
        assert plans.clear_plans(participant_id=participant_id, now=now_jst())
        app.run()
        assert {heading.value for heading in app.subheader} == {"学習計画"}
        assert app.button(key="dashboard-setup-plan").label == "学習計画を作る"
        assert not app.main.metric

    settings_version = participants.get_planning_data_version(participant_id)
    assert settings_version is not None
    StudyTargetArchiveService(db_path).archive_study_target(
        participant_id=participant_id,
        study_target_id=target_id,
        expected_version=settings_version,
    )
    app.run()

    assert not app.exception
    assert len(plans.list_by_participant(participant_id)) == 1
    if clear_plan:
        app.button(key="dashboard-setup-plan").click().run()
        assert app.title[-1].value == "学習内容"
    else:
        assert {heading.value for heading in app.subheader} == {"今日の予定"}
        assert any("変更内容が計画に反映されていません" in item.value for item in app.warning)
        app.button(key="dashboard-review-plan").click().run()
        assert app.title[-1].value == "学習計画"
        assert app.button(key="plan-setup-targets")


def _insert_active_plan(db_path, participant_id):
    now = now_jst()
    effective_from = now - timedelta(hours=1)
    horizon_end = effective_from + timedelta(days=7)
    source_version = ParticipantRepository(
        db_path
    ).get_planning_data_version(participant_id)
    assert source_version is not None

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO plans (
                participant_id,
                version_no,
                created_at,
                effective_from,
                horizon_end,
                source_planning_data_version
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                participant_id,
                1,
                to_db_utc(now),
                to_db_utc(effective_from),
                to_db_utc(horizon_end),
                source_version,
            ),
        )


def test_study_record_page_is_read_only_without_history(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        st,
        "page_link",
        lambda *args, **kwargs: None,
    )
    db_path = tmp_path / "today-summary.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    _insert_active_plan(db_path, participant_id)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1]
        / "pages"
        / "03_today_and_results.py"
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    assert not app.exception
    assert app.title[-1].value == "過去の記録"
    assert any(
        element.value == "まだ記録はありません。"
        for element in app.info
    )
    assert not app.radio
    assert not app.get("form")
    assert len(app.sidebar.chat_input) == 1


def test_plan_task_links_to_chat_instead_of_inline_result_form(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(
        st,
        "page_link",
        lambda *args, **kwargs: None,
    )
    db_path = tmp_path / "single-position-range.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(
        participant_id,
        now_jst(),
    )
    target_id = StudyTargetRepository(db_path).create(
        StudyTarget(
            id=0,
            participant_id=participant_id,
            kind=StudyTargetKind.MATERIAL,
            title="数学",
            unit_type=UnitType.PAGE,
            next_position=4,
            estimated_minutes_per_unit=5.0,
            ranges=[
                StudyTargetRange(
                    sequence_no=0,
                    start_position=4,
                    end_position=10,
                )
            ],
        )
    )
    _insert_active_plan(db_path, participant_id)

    now = now_jst()
    start_at = now.replace(
        minute=0,
        second=0,
        microsecond=0,
    )
    end_at = start_at + timedelta(minutes=30)
    with sqlite3.connect(db_path) as connection:
        plan_id = connection.execute(
            """
            SELECT id
            FROM plans
            WHERE participant_id = ?
            """,
            (participant_id,),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO plan_items (
                plan_id,
                study_target_id,
                start_at,
                end_at,
                origin,
                is_cancelled,
                cancelled_at,
                carried_from_plan_item_id,
                planned_minutes,
                range_start,
                range_end,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?, ?, ?)
            """,
            (
                plan_id,
                target_id,
                to_db_utc(start_at),
                to_db_utc(end_at),
                PlanItemOrigin.SYSTEM_GENERATED.value,
                30,
                4,
                4,
                to_db_utc(now),
            ),
        )

    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "app.py"
    )
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.switch_page("pages/02_plan.py").run()

    assert not app.exception
    assert not app.sidebar.radio
    assert "/未着手" not in {button.label for button in app.button}
    record_button = next(
        button
        for button in app.button
        if button.label == "マナで記録・変更"
    )
    record_button.click().run()

    assert not app.exception
    (toast,) = app.toast
    assert "この予定を選びました。" in toast.value
    assert "/完了" in toast.value and "この予定を別の日に移して" in toast.value
    assert toast.icon == ":material/info:"
    assert toast.proto.duration == 10
    assert any(
        key == f"manasuke_chat_{participant_id}_selected_item_id"
        and value == 1
        for key, value in app.session_state.items()
    )

    assert any("選択中の予定" in caption.value for caption in app.sidebar.caption)
    assert StudyResultRepository(db_path).get_by_plan_item(
        participant_id=participant_id, plan_item_id=1
    ) is None
    assert f"manasuke_chat_{participant_id}_open_sidebar" not in app.session_state
    app.run()
    assert not app.toast
    next(button for button in app.button if button.label == "マナで記録・変更").click().run()
    assert len(app.toast) == 1
    app.sidebar.chat_input[0].set_value("/完了").run()
    assert not app.toast
    assert app.sidebar.selectbox[0].value == 1
    next(button for button in app.sidebar.button if button.label == "記録を保存").click().run()

    assert not app.exception
    result = StudyResultRepository(db_path).get_by_plan_item(
        participant_id=participant_id,
        plan_item_id=1,
    )
    assert result is not None
    assert result.status.value == "COMPLETED"

    app.sidebar.chat_input[0].set_value("/記録の訂正").run()
    app.sidebar.selectbox[0].select(1).run()
    assert not app.exception
    save_button = next(
        button
        for button in app.button
        if button.label == "訂正を保存"
    )
    assert save_button.proto.disabled

    next(
        selectbox
        for selectbox in app.selectbox
        if selectbox.label == "訂正後の結果"
    ).select(StudyResultStatus.NOT_DONE).run()
    app.sidebar.checkbox[0].check().run()
    save_button = next(
        button
        for button in app.button
        if button.label == "訂正を保存"
    )
    assert not save_button.proto.disabled
    save_button.click().run()
    assert not app.exception
    assert not app.error
    result = StudyResultRepository(db_path).get_by_plan_item(
        participant_id=participant_id,
        plan_item_id=1,
    )
    assert result is None

    app.switch_page("app.py").run()
    assert not app.toast
    app.switch_page("pages/02_plan.py").run()
    assert not app.toast

    monkeypatch.setattr(st, "page_link", lambda *args, **kwargs: None)
    history_app = AppTest.from_file(
        Path(__file__).resolve().parents[1]
        / "pages"
        / "03_today_and_results.py"
    ).run()
    history_app.session_state[SESSION_AUTHENTICATED] = True
    history_app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    history_app.run()

    assert not history_app.exception
    assert "マナで訂正" not in {
        button.label for button in history_app.button
    }


@pytest.mark.parametrize(
    ("page_name", "intro_caption"),
    [
        (
            "01_learning_settings.py",
            "学習タスク・目標・学習できる時間を整え、計画に反映する設定を管理します。",
        ),
        (
            "02_plan.py",
            "現在利用できる計画を確認し、必要なときに新しい計画を作成・更新できます。",
        ),
        (
            "03_today_and_results.py",
            "今日の予定を確認し、取り組んだ結果を記録できます。",
        ),
    ],
)
def test_page_titles_have_no_intro_caption(
    monkeypatch,
    tmp_path,
    page_name,
    intro_caption,
):
    db_path = tmp_path / f"{page_name}.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1]
        / "pages"
        / page_name
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    assert not app.exception
    assert intro_caption not in {
        element.value for element in app.caption
    }


def _learning_app(monkeypatch, db_path, participant_id, page="pages/01_learning_settings.py"):
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    return app.switch_page(page).run()


@pytest.mark.parametrize("kind", [StudyTargetKind.MATERIAL, StudyTargetKind.THEME])
def test_create_and_edit_use_the_same_form_and_preserve_optional_inputs(monkeypatch, tmp_path, kind):
    from repositories.learning_policy_repository import LearningPolicyRepository

    db_path = tmp_path / "content.db"
    run_migrations(db_path)
    pid = "dashboard-user"
    ParticipantRepository(db_path).create(pid, now_jst())
    app = _learning_app(monkeypatch, db_path, pid)
    app.button(key="contents-empty-add").click().run()
    prefix = f"learning-draft:{pid}:content:"
    app.button(key=f"{prefix}save").click().run()
    assert len(app.error) == 2
    app.text_input(key=f"{prefix}title").set_value("英単語").run()
    app.radio(key=f"{prefix}kind").set_value(kind).run()
    if kind == StudyTargetKind.MATERIAL:
        app.selectbox(key=f"{prefix}unit").set_value(UnitType.WORD).run()
        assert app.number_input(key=f"{prefix}range-start-0").value is None
        assert app.number_input(key=f"{prefix}range-end-0").value is None
        app.number_input(key=f"{prefix}range-start-0").set_value(20)
        app.number_input(key=f"{prefix}range-end-0").set_value(50)
        app.button(key=f"{prefix}add-range").click().run()
        app.number_input(key=f"{prefix}range-start-1").set_value(70)
        app.number_input(key=f"{prefix}range-end-1").set_value(80)
    else:
        from domain.study_cadence import StudyPattern

        app.radio(key=f"{prefix}pattern").set_value(StudyPattern.FINISH)
    app.button(key=f"{prefix}save").click().run()
    assert not app.error and not app.exception
    repo = StudyTargetRepository(db_path)
    (target,) = repo.list_active_by_participant(pid)
    assert [toast.value for toast in app.toast] == ["学習内容を追加しました"]
    assert target.kind == kind and target.deadline_date is None
    policy = LearningPolicyRepository(db_path).get_by_study_target(pid, target.id)
    assert policy.purpose == "" and policy.policy_priority.value == "MEDIUM"
    assert target.ranges == ([StudyTargetRange(0, 20, 50), StudyTargetRange(1, 70, 80)] if kind == StudyTargetKind.MATERIAL else [])
    assert target.use_auto_estimate == (kind == StudyTargetKind.MATERIAL)

    app.button(key=f"content-edit-{target.id}").click().run()
    deadline = now_jst().date() + timedelta(days=10)
    app.date_input(key=f"{prefix}deadline").set_value(deadline)
    app.button(key=f"{prefix}save").click().run()
    assert not app.error and not app.exception
    assert repo.get_by_id(pid, target.id).deadline_date == deadline
    app.button(key=f"content-edit-{target.id}").click().run()
    app.date_input(key=f"{prefix}deadline").set_value(None)
    app.button(key=f"{prefix}save").click().run()
    assert not app.error and not app.exception
    assert repo.get_by_id(pid, target.id).deadline_date is None
    assert repo.get_by_id(pid, target.id).ranges == target.ranges


def test_scope_move_uses_the_selected_id_and_respects_goal_state(monkeypatch, tmp_path, material_target, goal):
    db_path = tmp_path / "scope.db"
    run_migrations(db_path)
    pid = material_target.participant_id
    ParticipantRepository(db_path).create(pid, now_jst())
    targets = StudyTargetRepository(db_path)
    original = replace(material_target, next_position=4, ranges=[StudyTargetRange(0, 1, 10)])
    target_id = targets.create(original)
    other_id = targets.create(original)
    goals = GoalRepository(db_path)
    goal_id = goals.create(replace(goal, study_target_id=target_id))
    _insert_active_plan(db_path, pid)
    app = _learning_app(monkeypatch, db_path, pid)
    prefix = f"learning-draft:{pid}:content:"
    assert app.segmented_control(key=f"contents-scope-{pid}").options == ["一覧", "休止中"]
    assert app.button(key=f"content-exclude-{target_id}").label == "休止"
    app.button(key=f"content-exclude-{target_id}").click().run()
    assert any("関連する目標も" in caption.value for caption in app.caption)
    app.button(key=f"{prefix}cancel").click().run()
    assert len(targets.list_active_by_participant(pid)) == 2
    app.button(key=f"content-exclude-{target_id}").click().run()
    assert app.button(key=f"{prefix}save").label == "休止のみ"
    app.button(key=f"{prefix}save").click().run()
    assert not app.exception and not app.error
    assert [t.id for t in targets.list_active_by_participant(pid)] == [other_id]
    assert not goals.list_active_by_participant(pid)
    app.segmented_control(key=f"contents-scope-{pid}").set_value("archive").run()
    assert not any(button.key == f"content-restore-{other_id}" for button in app.button)
    assert app.button(key=f"content-restore-{target_id}").label == "再開"
    app.button(key=f"content-restore-{target_id}").click().run()
    app.button(key=f"{prefix}save").click().run()
    assert not app.exception and not app.error
    assert targets.get_by_id(pid, target_id).next_position == original.next_position
    assert targets.get_by_id(pid, target_id).ranges == original.ranges
    assert [g.id for g in goals.list_by_participant(pid) if g.archived_at] == [goal_id]
    assert len(PlanRepository(db_path).list_by_participant(pid)) == 1


@pytest.mark.parametrize("restore", [False, True])
def test_scope_conflict_requires_reopening_confirmation(monkeypatch, tmp_path, theme_target, restore):
    db_path = tmp_path / "scope-conflict.db"
    run_migrations(db_path)
    pid = theme_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(pid, now_jst())
    repository = StudyTargetRepository(db_path)
    target_id = repository.create(theme_target)
    if restore:
        StudyTargetArchiveService(db_path).archive_study_target(
            participant_id=pid, study_target_id=target_id, expected_version=participants.get_planning_data_version(pid),
        )
    app = _learning_app(monkeypatch, db_path, pid)
    if restore:
        app.segmented_control(key=f"contents-scope-{pid}").set_value("archive").run()
    operation = "restore" if restore else "exclude"
    app.button(key=f"content-{operation}-{target_id}").click().run()
    repository.create(replace(theme_target, title="別の内容"))
    prefix = f"learning-draft:{pid}:content:"
    app.button(key=f"{prefix}save").click().run()
    assert any("他の操作で" in warning.value for warning in app.warning)
    assert (repository.get_by_id(pid, target_id).archived_at is not None) == restore
    app.button(key=f"{prefix}reload").click().run()
    app.button(key=f"content-{operation}-{target_id}").click().run()
    app.button(key=f"{prefix}save").click().run()
    assert not app.exception and not app.error
    assert (repository.get_by_id(pid, target_id).archived_at is not None) != restore


def test_scope_failed_save_can_retry_without_previewing_a_plan(monkeypatch, tmp_path, theme_target):
    db_path = tmp_path / "scope-failure.db"
    run_migrations(db_path)
    pid = theme_target.participant_id
    ParticipantRepository(db_path).create(pid, now_jst())
    repo = StudyTargetRepository(db_path)
    target_id = repo.create(theme_target)
    _insert_active_plan(db_path, pid)
    app = _learning_app(monkeypatch, db_path, pid)
    app.button(key=f"content-exclude-{target_id}").click().run()
    prefix = f"learning-draft:{pid}:content:"
    with monkeypatch.context() as patch:
        patch.setattr(StudyTargetArchiveService, "archive_study_target", Mock(side_effect=sqlite3.OperationalError("failed")))
        app.button(key=f"{prefix}review").click().run()
    assert app.error and not app.toast and not app.exception
    assert app.title[-1].value == "学習を休止"
    assert repo.get_by_id(pid, target_id).archived_at is None
    app.button(key=f"{prefix}review").click().run()
    assert app.title[-1].value == "学習計画"
    assert repo.get_by_id(pid, target_id).archived_at is not None
    assert len(PlanRepository(db_path).list_by_participant(pid)) == 1


def test_scope_empty_states_and_load_retry(monkeypatch, tmp_path):
    db_path = tmp_path / "empty.db"
    run_migrations(db_path)
    pid = "empty-user"
    ParticipantRepository(db_path).create(pid, now_jst())
    app = _learning_app(monkeypatch, db_path, pid)
    with monkeypatch.context() as patch:
        patch.setattr(StudyTargetRepository, "list_by_participant", Mock(side_effect=sqlite3.OperationalError("read failed")))
        app.run()
    assert any("学習内容を読み込めませんでした" in error.value for error in app.error)
    app.button(key="contents-reload").click().run()
    assert not app.error and not app.exception
    assert any("まだ学習内容がありません" in item.value for item in app.info)
    app.segmented_control(key=f"contents-scope-{pid}").set_value("archive").run()
    assert any("休止中の学習内容はありません" in item.value for item in app.info)


def test_weekly_delete_removes_only_the_selected_slot_on_save(monkeypatch, tmp_path, theme_target):
    from repositories.availability_repository import AvailabilityRepository

    db_path = tmp_path / "weekly-delete.db"
    run_migrations(db_path)
    pid = theme_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(pid, now_jst())
    participants.save_time_settings(
        participant_id=pid, mode=PlanningTimeMode.DETAILED, daily_target_minutes=None,
    )
    StudyTargetRepository(db_path).create(theme_target)
    repository = AvailabilityRepository(db_path)
    morning, evening, tuesday = (
        AvailableTime(0, 540, 600), AvailableTime(0, 1080, 1200), AvailableTime(1, 540, 600),
    )
    repository.replace_available_times(pid, [morning, evening, tuesday])
    app = _learning_app(monkeypatch, db_path, pid, "pages/02_plan.py")
    prefix = f"learning-draft:{pid}:time:"
    app.button(key=f"{prefix}change").click().run()
    app.button(key=f"{prefix}edit-day-0").click().run()
    assert any(heading.value == "毎週の時間帯" for heading in app.subheader)
    delete = app.button(key=f"{prefix}slot-1-delete")
    assert delete.proto.icon == ":material/delete_outline:"
    delete.click().run()

    assert app.selectbox(key=f"{prefix}slot-2-start").value == "18:00"
    assert repository.list_available_times(pid) == [morning, evening, tuesday]
    app.button(key=f"{prefix}cancel").click().run()
    assert repository.list_available_times(pid) == [morning, evening, tuesday]

    app.button(key=f"{prefix}change").click().run()
    app.button(key=f"{prefix}edit-day-0").click().run()
    app.button(key=f"{prefix}slot-1-delete").click().run()
    app.button(key=f"{prefix}save").click().run()
    assert repository.list_available_times(pid) == [evening, tuesday]
    assert not app.exception and not app.error


def test_weekly_time_copy_and_dated_exception_save_together(monkeypatch, tmp_path):
    from datetime import time

    from repositories.availability_repository import AvailabilityRepository

    db_path = tmp_path / "weekly.db"
    run_migrations(db_path)
    pid = "dashboard-user"
    ParticipantRepository(db_path).create(pid, now_jst())
    StudyTargetRepository(db_path).create(StudyTarget(0, pid, StudyTargetKind.THEME, "英作文"))
    app = _learning_app(monkeypatch, db_path, pid, "pages/02_plan.py")
    app.button(key="plan-setup-time").click().run()
    prefix = f"learning-draft:{pid}:time:"
    app.radio(key=f"{prefix}mode").set_value(PlanningTimeMode.DETAILED).run()
    app.button(key=f"{prefix}edit-day-0").click().run()
    app.button(key=f"{prefix}add-slot-0").click().run()
    assert app.selectbox(key=f"{prefix}slot-1-start").value is None
    app.selectbox(key=f"{prefix}slot-1-start").set_value("18:00")
    app.selectbox(key=f"{prefix}slot-1-end").set_value("20:00").run()
    app.multiselect(key=f"{prefix}copy-days-0").set_value([1, 2, 3, 4]).run()
    app.button(key=f"{prefix}copy-0").click().run()
    app.button(key=f"{prefix}add-event").click().run()
    date = now_jst().date() + timedelta(days=2)
    app.radio(key=f"{prefix}event-6-kind").set_value("busy").run()
    app.date_input(key=f"{prefix}event-6-date").set_value(date)
    app.time_input(key=f"{prefix}event-6-start").set_value(time(18))
    app.time_input(key=f"{prefix}event-6-end").set_value(time(19))
    app.button(key=f"{prefix}save").click().run()
    assert not app.exception and not app.error
    repository = AvailabilityRepository(db_path)
    assert [(slot.weekday, slot.start_minute_of_day, slot.end_minute_of_day)
            for slot in repository.list_available_times(pid)] == [(day, 1080, 1200) for day in range(5)]
    assert repository.list_dated_events(participant_id=pid, kind="busy")[0].start_at.astimezone(JST).date() == date
    assert [toast.value for toast in app.toast] == ["変更を保存しました"]


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_time_settings_save_shows_success_without_generating(monkeypatch, tmp_path, mode):
    db_path = tmp_path / "time-settings.db"
    run_migrations(db_path)
    pid = "time-settings-user"
    participants = ParticipantRepository(db_path)
    participants.create(pid, now_jst())
    StudyTargetRepository(db_path).create(StudyTarget(0, pid, StudyTargetKind.THEME, "英作文"))
    app = _learning_app(monkeypatch, db_path, pid, "pages/02_plan.py")
    app.button(key="plan-setup-time").click().run()
    prefix = f"learning-draft:{pid}:time:"
    app.radio(key=f"{prefix}mode").set_value(mode).run()
    if mode == PlanningTimeMode.DAILY_TARGET:
        app.number_input(key=f"{prefix}weekday").set_value(62)
        app.number_input(key=f"{prefix}weekend").set_value(120)
        app.button(key=f"{prefix}save").click().run()
        assert app.error and not app.toast
        assert participants.get_time_settings(pid).mode is None
        app.number_input(key=f"{prefix}weekday").set_value(75)
    app.button(key=f"{prefix}save").click().run()
    assert not app.exception and not app.error
    assert [toast.value for toast in app.toast] == ["変更を保存しました"]
    settings = participants.get_time_settings(pid)
    assert settings.mode == mode
    assert settings.daily_target_minutes == (75 if mode == PlanningTimeMode.DAILY_TARGET else None)
    assert settings.weekend_target_minutes == (120 if mode == PlanningTimeMode.DAILY_TARGET else None)
    assert not PlanRepository(db_path).list_by_participant(pid)
    app.run()
    assert not app.toast


def test_today_completion_counts_individual_items_across_grouped_cards(tmp_path, theme_target, monkeypatch):
    db = tmp_path / "completion.db"
    run_migrations(db)
    now = datetime(2026, 12, 15, 12, tzinfo=JST)
    pid = theme_target.participant_id
    participants = ParticipantRepository(db)
    participants.create(pid, now)
    target_id = StudyTargetRepository(db).create(theme_target)
    archived_id = StudyTargetRepository(db).create(replace(theme_target, title="過去のタスク"))
    with sqlite3.connect(db) as conn:
        version = participants.get_planning_data_version(pid)
        conn.execute("UPDATE study_targets SET archived_at=? WHERE id=?", (to_db_utc(now), archived_id))
        for plan_id, start in [(1, now - timedelta(hours=10)), (2, now + timedelta(days=1))]:
            conn.execute(
                """INSERT INTO plans (id, participant_id, version_no, created_at, effective_from,
                horizon_end, source_planning_data_version, planning_time_mode, daily_target_minutes)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'DAILY_TARGET', 60)""",
                (plan_id, pid, plan_id, to_db_utc(now), to_db_utc(start),
                 to_db_utc(start + timedelta(days=7)), version),
            )
        for index in range(1, 9):
            conn.execute(
                """INSERT INTO plan_items (id, plan_id, study_target_id, study_date, sequence_in_day,
                origin, is_cancelled, cancelled_at, carried_from_plan_item_id, planned_minutes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 10, ?)""",
                (index, 2 if index == 8 else 1, archived_id if index == 7 else target_id,
                 now.date().isoformat(), index, "USER_CREATED" if index == 5 else "SYSTEM_GENERATED",
                 int(index == 6), to_db_utc(now) if index == 6 else None,
                 3 if index == 5 else None, to_db_utc(now)),
            )
        for index, status in enumerate(("COMPLETED", "COMPLETED", "PARTIAL", "NOT_DONE"), 1):
            conn.execute(
                """INSERT INTO study_results (participant_id, plan_item_id, study_target_id, status,
                created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (pid, index, target_id, status, to_db_utc(now), to_db_utc(now)),
            )
    app = AppTest.from_string(
        "from ui.dashboard import render_dashboard\n"
        "from datetime import datetime\n"
        "from domain.time_rules import JST\n"
        f"render_dashboard(participant_id={pid!r}, db_path={str(db)!r}, "
        "now=datetime(2026,12,15,12,tzinfo=JST))"
    ).run()
    assert not app.exception
    assert {m.label: m.value for m in app.metric} == {"予定": "4件", "今日の達成率": "50%"}
    assert app.get("progress")[0].proto.value == 50
    assert app.get("progress")[0].proto.text == "完了 2/4件 · 未着手 1件 · 未記録 1件"
    assert len(app.expander) == 1
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))
    monkeypatch.setattr("domain.time_rules.now_jst", lambda: now)
    plan_app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages/02_plan.py")
    plan_app.session_state[SESSION_AUTHENTICATED] = True
    plan_app.session_state[SESSION_PARTICIPANT_ID] = pid
    plan_app.run()
    next(radio for radio in plan_app.radio if radio.label == "表示する計画").set_value("現在の学習計画").run()
    assert not plan_app.exception
    assert any(caption.value == "予定：4件" for caption in plan_app.caption)
    assert any(metric.label == "予定" and metric.value == "4件" for metric in plan_app.metric)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE study_results SET status='COMPLETED' WHERE plan_item_id=4")
    app.run()
    assert app.metric[-1].value == "75%"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE plan_items SET study_date=? WHERE id=5", ((now.date() + timedelta(days=1)).isoformat(),))
    app.run()
    assert {m.label: m.value for m in app.metric} == {"予定": "3件", "今日の達成率": "100%"}
    plan_app.run()
    assert any(caption.value == "予定：3件" for caption in plan_app.caption)
    assert any(caption.value == "予定：1件" for caption in plan_app.caption)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE plan_items SET study_date=? WHERE id=5", (now.date().isoformat(),))
        conn.execute("UPDATE plan_items SET is_cancelled=1, cancelled_at=? WHERE id IN (3, 4)", (to_db_utc(now),))
    app.run()
    assert app.metric[-1].value == "67%"
    assert app.get("progress")[0].proto.value == 67
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE plan_items SET is_cancelled=1, cancelled_at=?", (to_db_utc(now),))
    app.run()
    assert not app.metric
    assert not app.info
    assert not app.get("progress")
    assert any("今日の学習予定はありません" in caption.value for caption in app.caption)
