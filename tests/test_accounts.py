from datetime import datetime
from types import SimpleNamespace

import pytest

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
        }
    )
    monkeypatch.setattr(session, "st", fake_st)
    monkeypatch.setattr(session, "get_db_path", lambda: db_path)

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
