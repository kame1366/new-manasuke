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


def test_first_use_home_shows_two_setup_cards_in_one_row(
    monkeypatch,
    tmp_path,
):
    db_path = tmp_path / "dashboard.db"
    run_migrations(db_path)
    ParticipantRepository(db_path).create("dashboard-user", now_jst())
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "app.py"
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = "dashboard-user"
    app.run()

    assert not app.exception
    (row,) = [block for block in app.main.get("flex_container") if block.get("column")]
    card_headings = [[entry.value for entry in column.markdown] for column in row.get("column")]
    assert card_headings == [
        ["**STEP 1｜学習タスク**"],
        ["**STEP 2｜学習計画**"],
    ]
    assert not app.main.info
    assert not any("最初の一歩" in caption.value for caption in app.main.caption)

    app.button(key="dashboard-setup-plan").click().run()
    assert not app.exception
    assert app.title[-1].value == "学習計画"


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
    button_labels = {button.label for button in app.button}
    assert "今日の学習を確認する" not in button_labels
    assert "学習設定を変更する" not in button_labels
    assert not any(
        element.label == "7日間の学習計画を見る"
        for element in app.get("page_link")
    )


@pytest.mark.parametrize("clear_plan", [False, True])
def test_home_returns_to_setup_after_the_last_target_is_archived(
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
        assert {heading.value for heading in app.subheader} == {"学習を始める準備"}
        (row,) = [block for block in app.main.get("flex_container") if block.get("column")]
        assert [col.button[0].label for col in row.get("column")] == [
            "学習タスクを確認する",
            "学習計画を作成する",
        ]
        assert not app.main.info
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
    assert {heading.value for heading in app.subheader} == {"学習を始める準備"}
    assert [entry.value for entry in app.markdown if entry.value.startswith("**STEP")] == [
        "**STEP 1｜学習タスク**",
        "**STEP 2｜学習計画**",
    ]
    assert app.button(key="dashboard-setup-plan").label == (
        "学習計画を作成する" if clear_plan else "学習計画を確認する"
    )
    app.button(key="dashboard-setup-targets").click().run()
    assert not app.exception
    assert app.title[-1].value == "学習設定"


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
    assert result is not None
    assert result.status == StudyResultStatus.NOT_DONE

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


@pytest.mark.parametrize("kind", [StudyTargetKind.MATERIAL, StudyTargetKind.THEME])
def test_study_target_creation_uses_latest_planning_version(
    monkeypatch,
    tmp_path,
    kind,
):
    monkeypatch.setattr(
        st,
        "page_link",
        Mock(),
    )
    db_path = tmp_path / "study-target-version.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1]
        / "pages"
        / "01_learning_settings.py"
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    assert not app.exception
    version_key = f"study_target_create_{participant_id}_version"
    assert app.session_state[version_key] == 0

    # Simulate another page changing planning data while this page is inactive.
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            UPDATE participants
            SET planning_data_version = planning_data_version + 1
            WHERE id = ?
            """,
            (participant_id,),
        )

    prefix = f"study_target_create_{participant_id}_0"
    app.radio(key=f"{prefix}_kind").set_value(kind)
    app.text_input(key=f"{prefix}_title").set_value("試用の学習タスク").run()
    assert not any(
        field.label == "説明・メモ（任意）" for field in app.text_area
    )
    assert not any(
        field.label.startswith("現在位置") for field in app.number_input
    )
    if kind == StudyTargetKind.MATERIAL:
        app.number_input(key=f"{prefix}_base_start").set_value(20)
        app.number_input(key=f"{prefix}_base_end").set_value(30)
        app.checkbox(key=f"{prefix}_advanced").check().run()
        app.button(key=f"{prefix}_add_range").click().run()

    app.button(key=f"{prefix}_submit").click().run()

    assert not app.exception
    assert not app.error
    (target,) = StudyTargetRepository(db_path).list_by_participant(
        participant_id
    )
    assert [message.value for message in app.toast] == [f"学習タスク（ID: {target.id}）を登録しました。"]
    app.run()
    assert not app.toast
    assert target.title == "試用の学習タスク"
    assert target.kind == kind
    assert target.note is None
    if kind == StudyTargetKind.MATERIAL:
        assert target.next_position == 20
        assert target.ranges == [
            StudyTargetRange(0, 20, 30),
            StudyTargetRange(1, 101, 120),
        ]
    else:
        assert target.next_position is None
        assert not target.ranges

    edit_prefix = f"study_target_edit_{participant_id}_0_{target.id}"
    app.text_input(key=f"{edit_prefix}_title").set_value("編集後の学習タスク")
    deadline = now_jst().date() + timedelta(days=20)
    app.checkbox(key=f"{edit_prefix}_has_deadline").check()
    app.date_input(key=f"{edit_prefix}_deadline_date").set_value(deadline)
    editor = next(expander for expander in app.expander if "登録済みの学習タスクを編集" in expander.label)
    next(button for button in editor.button if button.label == "変更を保存").click().run()
    assert not app.error
    assert [message.value for message in app.toast] == ["学習タスクと学習方針を更新しました。"]
    assert StudyTargetRepository(db_path).get_by_id(participant_id, target.id).deadline_date == deadline
    app.run()
    assert not app.toast
    for revision, selected_deadline in ((1, deadline + timedelta(days=3)), (2, None)):
        edit_prefix = f"study_target_edit_{participant_id}_{revision}_{target.id}"
        if selected_deadline is None:
            app.checkbox(key=f"{edit_prefix}_has_deadline").uncheck()
        else:
            app.date_input(key=f"{edit_prefix}_deadline_date").set_value(selected_deadline)
        editor = next(expander for expander in app.expander if "登録済みの学習タスクを編集" in expander.label)
        next(button for button in editor.button if button.label == "変更を保存").click().run()
        assert not app.error
        assert StudyTargetRepository(db_path).get_by_id(participant_id, target.id).deadline_date == selected_deadline
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE participants SET planning_data_version=planning_data_version+1 WHERE id=?", (participant_id,))
    edit_prefix = f"study_target_edit_{participant_id}_3_{target.id}"
    app.checkbox(key=f"{edit_prefix}_has_deadline").check()
    app.date_input(key=f"{edit_prefix}_deadline_date").set_value(deadline)
    editor = next(expander for expander in app.expander if "登録済みの学習タスクを編集" in expander.label)
    next(button for button in editor.button if button.label == "変更を保存").click().run()
    assert app.error
    assert StudyTargetRepository(db_path).get_by_id(participant_id, target.id).deadline_date is None


def test_archive_settings_only_manages_study_targets(
    monkeypatch,
    tmp_path,
    material_target,
    goal,
):
    db_path = tmp_path / "archive-settings.db"
    run_migrations(db_path)
    participant_id = material_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(participant_id, now_jst())
    targets = StudyTargetRepository(db_path)
    deadline = now_jst().date() + timedelta(days=7)
    title = "長い日本語の学習タスク名" * 10
    original = replace(
        material_target,
        title=title,
        deadline_date=deadline,
        next_position=4,
        ranges=[StudyTargetRange(0, 1, 10), StudyTargetRange(1, 20, 30)],
    )
    target_id = targets.create(original)
    other_id = targets.create(replace(original, deadline_date=None))
    goals = GoalRepository(db_path)
    goals.create(replace(goal, study_target_id=target_id))
    _insert_active_plan(db_path, participant_id)
    initial_version = participants.get_planning_data_version(participant_id)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py"
    )
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.query_params["section"] = "archive"
    app.run()
    assert not app.exception
    prefix = f"archive_settings_{participant_id}"
    row = f"{prefix}_target_{target_id}"
    other_row = f"{prefix}_target_{other_id}"
    state_key = f"{prefix}_state"

    archive_tab = next(tab for tab in app.tabs if tab.label == "アーカイブ・復元")
    assert not archive_tab.expander
    assert not archive_tab.selectbox
    assert not archive_tab.checkbox
    assert app.segmented_control(key=state_key).options == ["学習中 2件", "アーカイブ済み 0件"]
    assert app.segmented_control(key=state_key).value == "active"
    assert any(deadline.strftime("%Y/%m/%d") in c.value for c in archive_tab.caption)
    assert app.button(key=f"{row}_archive").label == "アーカイブ"

    app.button(key=f"{row}_archive").click().run()
    assert app.button(key=f"{row}_confirm").label == "アーカイブする"
    assert not any(button.key == f"{other_row}_confirm" for button in app.button)
    assert any("関連する有効な目標" in c.value for c in app.caption)
    app.button(key=f"{row}_cancel").click().run()
    assert not any(button.label == "アーカイブする" for button in app.button)
    assert participants.get_planning_data_version(participant_id) == initial_version
    assert len(targets.list_active_by_participant(participant_id)) == 2
    assert not app.toast

    app.button(key=f"{row}_archive").click().run()
    app.segmented_control(key=state_key).set_value("archived").run()
    assert any("アーカイブ済みのタスクはありません" in info.value for info in app.info)
    app.segmented_control(key=state_key).set_value("active").run()
    assert not any(button.label == "アーカイブする" for button in app.button)
    app.button(key=f"{row}_archive").click().run()
    app.button(key=f"{row}_confirm").click().run()

    assert not app.exception
    assert not app.error
    assert [message.value for message in app.main.toast] == [f"{title}をアーカイブしました。"]
    assert len(app.toast) == 1
    assert app.segmented_control(key=state_key).value == "active"
    assert app.segmented_control(key=state_key).options == ["学習中 1件", "アーカイブ済み 1件"]
    assert [t.id for t in targets.list_active_by_participant(participant_id)] == [other_id]
    assert goals.list_by_participant(participant_id)[0].archived_at is not None
    assert len(PlanRepository(db_path).list_by_participant(participant_id)) == 1
    assert any("次回の計画作成・再計画で反映" in info.value for info in app.info)
    app.run()
    assert not app.toast

    app.segmented_control(key=state_key).set_value("archived").run()
    assert app.button(key=f"{row}_restore").label == "復元"
    app.button(key=f"{row}_restore").click().run()
    assert not app.exception
    assert not app.error
    assert [message.value for message in app.main.toast] == [f"{title}を復元しました。"]
    assert len(app.toast) == 1
    assert app.segmented_control(key=state_key).value == "archived"
    assert app.segmented_control(key=state_key).options == ["学習中 2件", "アーカイブ済み 0件"]
    assert any("アーカイブ済みのタスクはありません" in info.value for info in app.info)
    app.run()
    assert not app.toast
    restored = next(t for t in targets.list_active_by_participant(participant_id) if t.id == target_id)
    assert restored == replace(original, id=target_id)
    assert goals.list_by_participant(participant_id)[0].archived_at is not None
    assert participants.get_planning_data_version(participant_id) == initial_version + 2


@pytest.mark.parametrize("initially_archived", [False, True])
def test_archive_settings_conflict_requires_reload(monkeypatch, tmp_path, theme_target, initially_archived):
    db_path = tmp_path / "archive-conflict.db"
    run_migrations(db_path)
    participant_id = theme_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(participant_id, now_jst())
    targets = StudyTargetRepository(db_path)
    target_id = targets.create(theme_target)
    service = StudyTargetArchiveService(db_path)
    if initially_archived:
        service.archive_study_target(
            participant_id=participant_id, study_target_id=target_id,
            expected_version=participants.get_planning_data_version(participant_id),
        )
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.query_params["section"] = "archive"
    app.run()
    prefix = f"archive_settings_{participant_id}"
    row = f"{prefix}_target_{target_id}"
    state_key = f"{prefix}_state"
    assert app.segmented_control(key=state_key).value == ("archived" if initially_archived else "active")
    if not initially_archived:
        app.button(key=f"{row}_archive").click().run()

    # 別セッションが同じ対象を操作した場合も、古い操作で上書きしない。
    external_operation = service.restore_study_target if initially_archived else service.archive_study_target
    external_operation(
        participant_id=participant_id, study_target_id=target_id,
        expected_version=participants.get_planning_data_version(participant_id),
    )
    version = participants.get_planning_data_version(participant_id)
    action = "restore" if initially_archived else "confirm"
    app.button(key=f"{row}_{action}").click().run()
    assert not app.exception
    assert not app.toast
    assert any("最新の設定を読み込んでください" in error.value for error in app.error)
    assert participants.get_planning_data_version(participant_id) == version
    app.run()
    assert app.error and not app.toast
    assert not any(button.label == "アーカイブする" for button in app.button)
    app.button(key=f"{prefix}_reload").click().run()
    assert not app.error
    assert not app.toast
    assert app.segmented_control(key=state_key).value == ("archived" if initially_archived else "active")
    assert any("タスクはありません" in info.value for info in app.info)
    app.segmented_control(key=state_key).set_value("active" if initially_archived else "archived").run()
    assert app.button(key=f"{row}_{'archive' if initially_archived else 'restore'}").disabled is False



def test_archive_settings_save_failure_requires_retry(monkeypatch, tmp_path, theme_target):
    db_path = tmp_path / "archive-save-failure.db"
    run_migrations(db_path)
    participant_id = theme_target.participant_id
    participants = ParticipantRepository(db_path)
    participants.create(participant_id, now_jst())
    targets = StudyTargetRepository(db_path)
    target_id = targets.create(theme_target)
    initial_version = participants.get_planning_data_version(participant_id)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py"
    )
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    prefix = f"archive_settings_{participant_id}"
    row = f"{prefix}_target_{target_id}"
    app.button(key=f"{row}_archive").click().run()

    with monkeypatch.context() as patch:
        patch.setattr(
            StudyTargetArchiveService, "archive_study_target",
            Mock(side_effect=sqlite3.OperationalError("save failed")),
        )
        app.button(key=f"{row}_confirm").click().run()
    assert not app.exception
    assert not app.toast
    assert any("アーカイブ・復元処理に失敗しました" in error.value for error in app.error)
    assert participants.get_planning_data_version(participant_id) == initial_version
    assert [t.id for t in targets.list_active_by_participant(participant_id)] == [target_id]
    app.run()
    assert app.error and not app.toast
    assert app.button(key=f"{row}_archive").disabled
    app.button(key=f"{prefix}_reload").click().run()
    assert not app.error
    assert not app.toast
    assert not app.button(key=f"{row}_archive").disabled



def test_archive_settings_read_failure_can_reload(monkeypatch, tmp_path):
    db_path = tmp_path / "archive-read-failure.db"
    run_migrations(db_path)
    participant_id = "archive-read-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(
        Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py"
    )
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.query_params["section"] = "archive"
    with monkeypatch.context() as patch:
        patch.setattr(
            StudyTargetRepository, "list_by_participant",
            Mock(side_effect=sqlite3.OperationalError("read failed")),
        )
        app.run()
    assert not app.exception
    assert any("学習設定を読み込めませんでした" in error.value for error in app.error)
    assert not app.toast
    app.button(key=f"archive_settings_{participant_id}_retry_load").click().run()
    assert not app.exception
    assert not app.error
    assert app.segmented_control(key=f"archive_settings_{participant_id}_state").value == "active"


def test_archive_settings_empty(monkeypatch, tmp_path):
    db_path = tmp_path / "archive-empty.db"
    run_migrations(db_path)
    participant_id = "archive-empty-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    state_key = f"archive_settings_{participant_id}_state"
    assert not app.exception
    assert app.segmented_control(key=state_key).options == ["学習中 0件", "アーカイブ済み 0件"]
    assert any("学習中のタスクはありません" in info.value for info in app.info)
    app.segmented_control(key=state_key).set_value("archived").run()
    assert any("アーカイブ済みのタスクはありません" in info.value for info in app.info)


def test_weekly_availability_editor_can_add_a_time_slot(
    monkeypatch,
    tmp_path,
):
    db_path = tmp_path / "weekly-availability.db"
    run_migrations(db_path)
    participant_id = "dashboard-user"
    ParticipantRepository(db_path).create(participant_id, now_jst())
    StudyTargetRepository(db_path).create(
        StudyTarget(
            id=0,
            participant_id=participant_id,
            kind=StudyTargetKind.THEME,
            title="英作文練習",
        )
    )
    ParticipantRepository(db_path).save_time_settings(
        participant_id=participant_id,
        mode=PlanningTimeMode.DETAILED,
        daily_target_minutes=None,
    )
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(
        Path(__file__).resolve().parents[1]
        / "pages"
        / "01_learning_settings.py"
    ).run()
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()

    app.button(key=f"weekly_{participant_id}_add").click().run()

    assert not app.exception
    assert app.selectbox(key=f"weekly_{participant_id}_start_1")
    assert app.selectbox(key=f"weekly_{participant_id}_end_1")
    app.multiselect(key=f"weekly_{participant_id}_copy_to_0").select(1).run()
    app.button(key=f"weekly_{participant_id}_copy").click().run()
    assert [message.value for message in app.toast] == ["選択した曜日に時間帯をコピーしました。"]
    app.run()
    assert not app.toast
    app.button(key=f"weekly_{participant_id}_save").click().run()
    assert [message.value for message in app.toast] == ["学習可能時間を保存しました。"]
    app.run()
    assert not app.toast

    next(button for button in app.button if button.label == "時間を登録").click().run()
    assert [message.value for message in app.toast] == ["時間を登録しました。"]
    app.run()
    assert not app.toast
    event_editor = next(expander for expander in app.expander if "学習する｜" in expander.label)
    event_editor.checkbox[0].check()
    next(button for button in event_editor.button if button.label == "予定を削除").click().run()
    assert [message.value for message in app.toast] == ["予定を削除しました。"]
    app.run()
    assert not app.toast


@pytest.mark.parametrize("mode", list(PlanningTimeMode))
def test_time_settings_save_shows_success_after_rerun(monkeypatch, tmp_path, mode):
    db_path = tmp_path / "time-settings.db"
    run_migrations(db_path)
    participant_id = "time-settings-user"
    participants = ParticipantRepository(db_path)
    participants.create(participant_id, now_jst())
    StudyTargetRepository(db_path).create(
        StudyTarget(id=0, participant_id=participant_id, kind=StudyTargetKind.THEME, title="英作文")
    )
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "pages" / "01_learning_settings.py")
    app.session_state[SESSION_AUTHENTICATED] = True
    app.session_state[SESSION_PARTICIPANT_ID] = participant_id
    app.run()
    assert not app.toast
    assert any("時間設定モードを選んでください。" in warning.value for warning in app.warning)
    app.run()
    assert any("時間設定モードを選んでください。" in warning.value for warning in app.warning)

    app.radio(key=f"planning-time-mode-{participant_id}").set_value(mode).run()
    if mode == PlanningTimeMode.DAILY_TARGET:
        app.number_input(key=f"planning-daily-target-{participant_id}").set_value(62).run()
        app.button(key=f"save-planning-time-mode-{participant_id}").click().run()
        assert app.error and not app.toast
        assert participants.get_time_settings(participant_id).mode is None
        app.number_input(key=f"planning-daily-target-{participant_id}").set_value(75).run()
        app.number_input(key=f"planning-weekend-target-{participant_id}").set_value(122).run()
        app.button(key=f"save-planning-time-mode-{participant_id}").click().run()
        assert app.error and not app.toast
        assert participants.get_time_settings(participant_id).mode is None
        app.number_input(key=f"planning-weekend-target-{participant_id}").set_value(120).run()

    app.button(key=f"save-planning-time-mode-{participant_id}").click().run()

    assert not app.exception
    assert not app.error
    time_tab = next(tab for tab in app.tabs if tab.label == "学習できる時間")
    assert [message.value for message in app.toast] == ["時間設定を保存しました。"]
    assert app.toast[0].icon == ":material/check_circle:"
    assert app.toast[0].proto.duration == 4
    (tabs,) = app.get("tab_container")
    assert tabs.proto.tab_container.default_tab_index == 1
    settings = participants.get_time_settings(participant_id)
    assert settings.mode == mode
    assert settings.daily_target_minutes == (75 if mode == PlanningTimeMode.DAILY_TARGET else None)
    assert settings.weekend_target_minutes == (120 if mode == PlanningTimeMode.DAILY_TARGET else None)
    if mode == PlanningTimeMode.DAILY_TARGET:
        assert app.number_input(key=f"planning-daily-target-{participant_id}").value == 75
        assert app.number_input(key=f"planning-weekend-target-{participant_id}").value == 120
        assert [
            column.number_input[0].label for column in time_tab.get("column")
            if column.number_input
        ] == ["平日の学習目安（分）", "休日（土日）の学習目安（分）"]
    assert not any("平日120分" in message.value for message in time_tab.markdown)
    assert ("毎週の学習時間" in {heading.value for heading in time_tab.subheader}) == (
        mode == PlanningTimeMode.DETAILED
    )
    app.run()
    assert not app.toast
    app.button(key=f"save-planning-time-mode-{participant_id}").click().run()
    assert [message.value for message in app.toast] == ["時間設定を保存しました。"]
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
