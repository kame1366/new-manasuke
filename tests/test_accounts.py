import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from db.connection import transaction
from domain.time_rules import JST
from repositories.account_repository import AccountRepository
from repositories.participant_repository import ParticipantRepository
from scripts.migrate import run_migrations
from services.account_service import (
    AccountAlreadyExistsError,
    AccountService,
)
from services.passwords import hash_password, verify_password

PASSWORD = "correct horse battery staple"
ROOT = Path(__file__).resolve().parents[1]


def test_password_hash_is_salted_and_verifiable():
    first_hash = hash_password(PASSWORD)
    second_hash = hash_password(PASSWORD)

    assert first_hash != second_hash
    assert PASSWORD not in first_hash
    assert verify_password(PASSWORD, first_hash)
    assert not verify_password("incorrect password", first_hash)
    assert not verify_password(PASSWORD, None)


def test_registration_authentication_and_duplicate_account(tmp_path):
    db_path = tmp_path / "accounts.db"
    run_migrations(db_path)
    service = AccountService(db_path)
    repository = AccountRepository(db_path)

    assert service.create_account(" student-01 ", PASSWORD) == "student-01"
    assert repository.has_account("student-01")
    assert service.authenticate("student-01", PASSWORD)
    assert not service.authenticate("student-01", "incorrect password")
    assert not service.authenticate("missing-user", PASSWORD)

    with pytest.raises(AccountAlreadyExistsError):
        service.create_account("student-01", PASSWORD)


def test_existing_participant_id_cannot_be_claimed_without_credentials(
    tmp_path,
):
    db_path = tmp_path / "legacy.db"
    run_migrations(db_path)
    ParticipantRepository(db_path).create(
        "legacy-user",
        datetime(2026, 10, 15, 10, 0, tzinfo=JST),
    )
    service = AccountService(db_path)

    with pytest.raises(AccountAlreadyExistsError):
        service.create_account("legacy-user", PASSWORD)

    assert not service.authenticate("legacy-user", PASSWORD)


@pytest.mark.parametrize(
    "login_id",
    ("ab", "bad id", "-starts-with-symbol", "日本語ID"),
)
def test_registration_rejects_invalid_login_ids(tmp_path, login_id):
    db_path = tmp_path / "invalid.db"
    run_migrations(db_path)

    with pytest.raises(ValueError):
        AccountService(db_path).create_account(login_id, PASSWORD)


@pytest.mark.parametrize(
    "password",
    ("short", "x" * 129),
)
def test_registration_rejects_invalid_password_lengths(
    tmp_path,
    password,
):
    db_path = tmp_path / "invalid-password.db"
    run_migrations(db_path)

    with pytest.raises(ValueError):
        AccountService(db_path).create_account("valid-user", password)


def test_session_registration_and_login(monkeypatch, tmp_path):
    from ui import session

    db_path = tmp_path / "session.db"
    run_migrations(db_path)
    fake_st = SimpleNamespace(
        session_state={
            "manasuke_authenticated": True,
            "manasuke_participant_id": "legacy-user",
        },
        context=SimpleNamespace(cookies={}),
        get_option=lambda _: "",
        html=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(session, "st", fake_st)
    monkeypatch.setattr(session, "get_db_path", lambda: db_path)
    monkeypatch.setattr(session, "_read_browser_cookie", lambda: None)

    assert not session.is_authenticated()
    assert (
        session.register_account(
            login_id="session-user",
            password=PASSWORD,
        )
        == "session-user"
    )
    assert session.is_authenticated()
    assert session.current_participant_id() == "session-user"
    assert "manasuke_authenticated" not in fake_st.session_state
    assert "manasuke_participant_id" not in fake_st.session_state

    session.logout()
    assert not session.is_authenticated()
    assert session.authenticate(
        login_id="session-user",
        password=PASSWORD,
    )
    assert session.current_participant_id() == "session-user"


def test_persistent_session_restores_after_refresh_and_logout_revokes_it(monkeypatch, tmp_path):
    from ui import session

    db_path = tmp_path / "sessions.db"
    run_migrations(db_path)
    html = []
    fake_st = SimpleNamespace(
        session_state={},
        context=SimpleNamespace(cookies={}),
        get_option=lambda _: "",
        html=lambda body, **kwargs: html.append(body),
    )
    monkeypatch.setattr(session, "st", fake_st)
    monkeypatch.setattr(session, "get_db_path", lambda: db_path)
    monkeypatch.setattr(session, "_read_browser_cookie", lambda: None)
    AccountService(db_path).create_account("student-01", PASSWORD)

    assert not session.is_authenticated()
    assert not session.authenticate(login_id="student-01", password="wrong password")
    assert session.authenticate(login_id="student-01", password=PASSWORD)
    assert session.is_authenticated()
    token = fake_st.session_state["manasuke_session_token"]
    assert token in html[-1]
    assert '"maxAge": 2592000' in html[-1]
    with transaction(db_path) as connection:
        row = connection.execute("SELECT token_hash, participant_id FROM account_sessions").fetchone()
        assert tuple(row) == (hashlib.sha256(token.encode("ascii")).hexdigest(), "student-01")

    # A new WebSocket connection has empty Streamlit session state.
    fake_st.context.cookies[session.SESSION_COOKIE] = token
    fake_st.session_state = {}
    assert session.is_authenticated()
    assert session.current_participant_id() == "student-01"

    # Logging out must also invalidate other connections using this same token.
    other_tab_state = fake_st.session_state.copy()
    session.logout()
    assert not session.is_authenticated()
    assert '"maxAge": 0' in html[-1]
    assert session.current_participant_id() is None
    fake_st.session_state = other_tab_state
    assert not session.is_authenticated()
    fake_st.session_state = {}
    assert not session.is_authenticated()


def test_session_expiry_tampering_and_independent_logins(tmp_path):
    db_path = tmp_path / "sessions.db"
    run_migrations(db_path)
    service = AccountService(db_path)
    login_id, first_token = service.create_account_and_session("student-01", PASSWORD)
    second_token = service.authenticate_and_create_session(login_id, PASSWORD)
    assert second_token is not None and second_token != first_token
    assert service.resolve_session(first_token) == login_id
    assert service.resolve_session(second_token) == login_id
    assert service.resolve_session("student-01") is None
    assert service.resolve_session("0" * 64) is None

    service.revoke_session(first_token)
    assert service.resolve_session(first_token) is None
    assert service.resolve_session(second_token) == login_id
    with transaction(db_path) as connection:
        connection.execute("UPDATE account_sessions SET expires_at = '2000-01-01T00:00:00Z'")
    assert service.resolve_session(second_token) is None

    third_token = service.authenticate_and_create_session(login_id, PASSWORD)
    assert service.resolve_session(third_token) == login_id
    new_password = "another sufficiently long password"
    with transaction(db_path) as connection:
        connection.execute(
            "UPDATE participant_credentials SET password_hash = ? WHERE participant_id = ?",
            (hash_password(new_password), login_id),
        )
    assert service.resolve_session(third_token) is None
    fourth_token = service.authenticate_and_create_session(login_id, new_password)
    assert service.resolve_session(fourth_token) == login_id
    with transaction(db_path) as connection:
        connection.execute("DELETE FROM participant_credentials WHERE participant_id = ?", (login_id,))
    assert service.resolve_session(fourth_token) is None


def test_password_change_during_authentication_cannot_create_a_session(monkeypatch, tmp_path):
    db_path = tmp_path / "changed-password.db"
    run_migrations(db_path)
    service = AccountService(db_path)
    service.create_account("student-01", PASSWORD)

    def verify_and_change_password(password, password_hash):
        matches = verify_password(password, password_hash)
        with transaction(db_path) as connection:
            connection.execute(
                "UPDATE participant_credentials SET password_hash = ? WHERE participant_id = ?",
                (hash_password("replacement password"), "student-01"),
            )
        return matches

    monkeypatch.setattr("services.account_service.verify_password", verify_and_change_password)
    assert service.authenticate_and_create_session("student-01", PASSWORD) is None
    with transaction(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM account_sessions").fetchone()[0] == 0


def test_login_ui_restores_on_each_page_and_rejects_revoked_cookie(monkeypatch, tmp_path):
    from ui import session

    db_path = tmp_path / "browser.db"
    run_migrations(db_path)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))
    cookies = {}
    monkeypatch.setattr(type(st.context), "cookies", property(lambda _: cookies))
    app = AppTest.from_file(ROOT / "app.py").run()
    app.text_input(key="register_login_id").set_value("browser-user")
    app.text_input(key="register_password").set_value(PASSWORD)
    app.text_input(key="register_password_confirmation").set_value(PASSWORD)
    next(button for button in app.button if button.label == "アカウントを作成してログイン").click().run()
    assert not app.exception
    assert "ホーム" in {heading.value for heading in app.title}
    (home_header,) = [block for block in app.main.get("flex_container") if block.title]
    assert home_header.button[0].key == "home-logout"

    token = app.session_state["manasuke_session_token"]
    assert any(token in element.proto.body for element in app.get("html"))
    cookies[session.SESSION_COOKIE] = token

    for relative_path, title in (
        ("app.py", "ホーム"),
        ("pages/01_learning_settings.py", "学習内容"),
        ("pages/02_plan.py", "学習計画"),
        ("pages/03_today_and_results.py", "過去の記録"),
    ):
        reopened = AppTest.from_file(ROOT / relative_path).run()
        assert not reopened.exception
        assert reopened.session_state[session.SESSION_PARTICIPANT_ID] == "browser-user"
        assert title in {heading.value for heading in reopened.title}

    # Restore when the reverse proxy omits the cookie from the initial request.
    with monkeypatch.context() as browser_only:
        cookies.clear()
        browser_only.setattr(session, "_read_browser_cookie", lambda: token)
        reopened = AppTest.from_file(ROOT / "app.py").run()
        assert not reopened.exception
        assert "ホーム" in {heading.value for heading in reopened.title}
        assert reopened.session_state[session.SESSION_PARTICIPANT_ID] == "browser-user"
    cookies[session.SESSION_COOKIE] = token

    app.button(key="home-logout").click().run()
    assert not app.exception
    assert "Manasuke" in {heading.value for heading in app.title}
    assert any('"maxAge": 0' in element.proto.body for element in app.get("html"))

    # Even if the browser sends the old cookie, it cannot log in again.
    reopened = AppTest.from_file(ROOT / "app.py").run()
    assert not reopened.exception
    assert "Manasuke" in {heading.value for heading in reopened.title}
    reopened.text_input(key="login_id").set_value("browser-user")
    reopened.text_input(key="login_password").set_value(PASSWORD)
    next(button for button in reopened.button if button.label == "ログイン").click().run()
    assert not reopened.exception
    assert "ホーム" in {heading.value for heading in reopened.title}
    assert reopened.session_state["manasuke_session_token"] != token


def test_login_shows_a_retryable_message_for_a_database_outage(monkeypatch, tmp_path):
    db = tmp_path / "login-retry.db"
    run_migrations(db)
    AccountService(db).create_account("retry-user", PASSWORD)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db))

    from ui import session

    original_authenticate = session.authenticate

    def failed_authenticate(**_):
        raise sqlite3.OperationalError("database is locked")

    app = AppTest.from_file(ROOT / "app.py").run()
    monkeypatch.setattr(session, "authenticate", failed_authenticate)
    app.text_input(key="login_id").set_value("retry-user")
    app.text_input(key="login_password").set_value(PASSWORD)
    next(button for button in app.button if button.label == "ログイン").click().run()
    assert not app.exception
    assert any("時間をおいて再度ログイン" in message.value for message in app.error)
    monkeypatch.setattr(session, "authenticate", original_authenticate)
    next(button for button in app.button if button.label == "ログイン").click().run()
    assert not app.exception
    assert "ホーム" in {heading.value for heading in app.title}
