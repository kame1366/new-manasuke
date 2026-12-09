"""Regression tests for the password-protected account creation command."""

import sqlite3

import pytest

from repositories.account_repository import AccountRepository
from scripts.create_participant import create_participant
from scripts.migrate import run_migrations
from services.account_service import AccountAlreadyExistsError


def test_create_participant_creates_login_account_and_prevents_duplicate(
    tmp_path,
):
    db_path = tmp_path / "manasuke.db"
    with pytest.raises(FileNotFoundError):
        create_participant("student001", "a sufficiently long password", db_path)
    assert not db_path.exists()

    run_migrations(db_path)
    password = "a sufficiently long password"
    assert create_participant(" student001 ", password, db_path) == "student001"

    with sqlite3.connect(db_path) as conn:
        participant = conn.execute(
            "SELECT id, planning_data_version FROM participants"
        ).fetchone()
        credential = conn.execute(
            "SELECT password_hash FROM participant_credentials"
        ).fetchone()
        assert participant == ("student001", 0)
        assert password not in credential[0]
        assert conn.execute("SELECT COUNT(*) FROM study_targets").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 0

    with pytest.raises(AccountAlreadyExistsError):
        create_participant("student001", password, db_path)

    with pytest.raises(ValueError):
        create_participant("    ", password, db_path)


def test_create_participant_supports_default_db_path(monkeypatch, tmp_path):
    db_path = tmp_path / "manasuke.db"
    run_migrations(db_path)
    monkeypatch.setenv("MANASUKE_DB_PATH", str(db_path))

    assert (
        create_participant(
            "student002",
            "another sufficiently long password",
        )
        == "student002"
    )

    assert AccountRepository(db_path).has_account("student002")
