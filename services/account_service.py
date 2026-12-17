from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from domain.time_rules import UTC
from repositories.account_repository import AccountRepository
from services.passwords import hash_password, validate_password, verify_password

LOGIN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,31}\Z")
SESSION_TOKEN_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
SESSION_LIFETIME = timedelta(days=30)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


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
        return self._create_account(login_id, password)

    def create_account_and_session(self, login_id: str, password: str) -> tuple[str, str]:
        token = secrets.token_hex(32)
        normalized_id = self._create_account(login_id, password, session_token=token)
        return normalized_id, token

    def _create_account(
        self, login_id: str, password: str, *, session_token: str | None = None
    ) -> str:
        normalized_id = normalize_login_id(login_id)
        validate_password(password)
        password_hash = hash_password(password)
        now = datetime.now(UTC)
        login_session = (
            (_token_hash(session_token), now + SESSION_LIFETIME)
            if session_token is not None
            else None
        )

        try:
            self._repository.create(
                normalized_id,
                password_hash,
                now,
                login_session=login_session,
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
        return self._verified_password_hash(login_id, password) is not None

    def _verified_password_hash(self, login_id: str, password: str) -> str | None:
        try:
            normalized_id = normalize_login_id(login_id)
        except (TypeError, ValueError):
            normalized_id = ""

        if not isinstance(password, str) or len(password) > 128:
            return None

        password_hash = self._repository.get_password_hash(normalized_id)
        password_matches = verify_password(password, password_hash)
        return password_hash if password_matches else None

    def authenticate_and_create_session(self, login_id: str, password: str) -> str | None:
        password_hash = self._verified_password_hash(login_id, password)
        if password_hash is None:
            return None
        token = secrets.token_hex(32)
        now = datetime.now(UTC)
        created = self._repository.create_session(
            normalize_login_id(login_id), _token_hash(token), now + SESSION_LIFETIME, now,
            verified_password_hash=password_hash,
        )
        return token if created else None

    def resolve_session(self, token: str | None) -> str | None:
        if not isinstance(token, str) or not SESSION_TOKEN_PATTERN.fullmatch(token):
            return None
        return self._repository.get_session_participant(_token_hash(token), datetime.now(UTC))

    def revoke_session(self, token: str | None) -> None:
        if isinstance(token, str) and SESSION_TOKEN_PATTERN.fullmatch(token):
            self._repository.revoke_session(_token_hash(token))
