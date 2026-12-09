"""Create a password-protected account without study data.

Run from project root:
    python -m scripts.create_participant student001
Or interactively:
    python -m scripts.create_participant

Initialize the database first with: python -m scripts.migrate
"""
from __future__ import annotations

import argparse
import getpass
import sqlite3
from pathlib import Path

from services.account_service import AccountAlreadyExistsError, AccountService
from ui.runtime import get_db_path


def create_participant(
    participant_id: str,
    password: str,
    db_path: str | Path | None = None,
) -> str:
    """Create an account without any study settings.

    The function never creates a new database or overwrites a participant.
    """
    db_path = Path(db_path) if db_path is not None else get_db_path()
    if not db_path.is_file():
        raise FileNotFoundError(
            f"DBが見つかりません: {db_path}。"
            "まず python -m scripts.migrate を実行してください。"
        )

    return AccountService(db_path).create_account(participant_id, password)


def create_empty_participant(
    participant_id: str,
    password: str,
    db_path: str | Path | None = None,
) -> str:
    """Legacy-named alias for creating a participant account."""
    return create_participant(participant_id, password, db_path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manasukeにパスワード付きアカウントを登録する管理者用コマンド"
    )
    parser.add_argument(
        "login_id", nargs="?", help="新しいログインID（省略時は入力）"
    )
    parser.add_argument(
        "--db", type=Path, default=None, help="SQLiteファイル（省略時はMANASUKE_DB_PATH）"
    )
    args = parser.parse_args()
    login_id = args.login_id
    if login_id is None:
        login_id = input("登録するログインID: ")

    db_path = args.db if args.db is not None else get_db_path()
    password = getpass.getpass("初期パスワード: ")
    confirmation = getpass.getpass("初期パスワード（確認）: ")
    if password != confirmation:
        print("入力エラー: パスワードが一致しません。")
        return 1

    try:
        result = create_participant(login_id, password, db_path)
    except AccountAlreadyExistsError as exc:
        print(f"登録失敗: {exc}")
        return 1
    except ValueError as exc:
        print(f"入力エラー: {exc}")
        return 1
    except FileNotFoundError as exc:
        print(f"設定エラー: {exc}")
        return 1
    except sqlite3.Error as exc:
        print(f"DBエラー: {exc}。DBパスとマイグレーションを確認してください。")
        return 1

    print(f"登録成功: {result} (DB: {db_path})")
    print("StudyTarget、Goal、学習可能時間は未登録の初期状態です。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
