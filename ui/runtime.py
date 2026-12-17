from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


APP_ICON_PATH = Path(__file__).resolve().parents[1] / "static" / "mana-avatar.png"
DEFAULT_DB_PATH = Path(
    "data/manasuke.db"
)


def get_db_path() -> Path:
    raw = os.getenv(
        "MANASUKE_DB_PATH"
    )

    if raw is None:
        return DEFAULT_DB_PATH

    value = raw.strip()

    if not value:
        return DEFAULT_DB_PATH

    return Path(value)
