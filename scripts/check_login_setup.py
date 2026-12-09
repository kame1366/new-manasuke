"""Check the database and password account used for login."""

from __future__ import annotations

import argparse
import sqlite3

from repositories.account_repository import AccountRepository
from ui.runtime import get_db_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Manasukeアカウント設定の診断")
    parser.add_argument("login_id", nargs="?", help="確認するログインID")
    args = parser.parse_args()

    db_path = get_db_path()
    print(f"参照DB: {db_path.resolve()}")
    if not db_path.is_file():
        print("DBエラー: ファイルがありません。MANASUKE_DB_PATHを確認してください。")
        return 1

    try:
        repository = AccountRepository(db_path)
        count = repository.count_accounts()
        print(f"登録済みアカウント数: {count}")
        if args.login_id:
            if not repository.has_account(args.login_id.strip()):
                print("ログインIDエラー: パスワード認証用のアカウントがありません。")
                return 1
            print("指定したログインID: パスワード認証に利用できます。")
    except sqlite3.Error as exc:
        print(f"DBエラー: {exc}。マイグレーションを確認してください。")
        return 1

    print("診断OK: DBとアカウント情報を確認しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
