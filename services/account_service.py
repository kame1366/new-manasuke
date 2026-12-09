from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

from domain.time_rules import UTC
from repositories.account_repository import AccountRepository
from services.passwords import hash_password, validate_password, verify_password

LOGIN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,31}\Z")


class AccountAlreadyExistsError(ValueError):
    pass


def normalize_login_id(login_id: str) -> str:
    if not isinstance(login_id, str):
        raise TypeError("ログインIDを入力してください。")

    normalized = login_id.strip()
    if not LOGIN_ID_PATTERN.fullmatch(normalized):
        raise ValueError(
            "ログインIDは英数字で始まる3〜32文字とし、"
            "英数字・ピリオド・ハイフン・アンダースコアを使用してください。"
        )
    return normalized


class AccountService:
    def __init__(
        self,
        db_path: str | Path,
    ) -> None:
        self._repository = AccountRepository(db_path)

    def create_account(
        self,
        login_id: str,
        password: str,
    ) -> str:
        normalized_id = normalize_login_id(login_id)
        validate_password(password)

        try:
            self._repository.create(
                normalized_id,
                hash_password(password),
                datetime.now(UTC),
            )
        except sqlite3.IntegrityError as exc:
            raise AccountAlreadyExistsError(
                "このログインIDは既に使用されています。"
            ) from exc

        return normalized_id

    def authenticate(
        self,
        login_id: str,
        password: str,
    ) -> bool:
        try:
            normalized_id = normalize_login_id(login_id)
        except (TypeError, ValueError):
            normalized_id = ""

        if not isinstance(password, str) or len(password) > 128:
            return False

        password_hash = self._repository.get_password_hash(normalized_id)
        password_matches = verify_password(password, password_hash)
        return password_hash is not None and password_matches
