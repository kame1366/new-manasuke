from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite

from dotenv import load_dotenv


class ConfigurationError(RuntimeError):
    """
    必須environment configurationが
    不正・不足している場合のエラー。
    """


@dataclass(
    frozen=True,
    slots=True,
)
class Settings:
    openai_api_key: str
    openai_model: str

    openai_max_retries: int
    openai_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class ChatLimits:
    daily: int = 40
    per_minute: int = 5
    input_chars: int = 2_000
    body_bytes: int = 8 * 1024
    output_tokens: int = 800


def _read_limit(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be at least {minimum}")
    return value


@lru_cache
def get_chat_limits() -> ChatLimits:
    load_dotenv()
    defaults = ChatLimits()
    input_chars = _read_limit("CHAT_INPUT_MAX_CHARS", defaults.input_chars)
    if input_chars > 2**31 - 1:
        raise ConfigurationError("CHAT_INPUT_MAX_CHARS exceeds the widget limit")
    return ChatLimits(
        daily=_read_limit("CHAT_AI_DAILY_LIMIT", defaults.daily),
        per_minute=_read_limit("CHAT_AI_PER_MINUTE_LIMIT", defaults.per_minute),
        input_chars=input_chars,
        body_bytes=_read_limit("CHAT_AI_MAX_BODY_BYTES", defaults.body_bytes),
        output_tokens=_read_limit("CHAT_AI_MAX_OUTPUT_TOKENS", defaults.output_tokens, 16),
    )


@dataclass(frozen=True, slots=True)
class ChatAPISettings:
    api_key: str
    model: str
    timeout_seconds: float


@lru_cache
def get_chat_api_settings() -> ChatAPISettings:
    load_dotenv()
    timeout = _read_timeout_seconds()
    if not isfinite(timeout):
        raise ConfigurationError("OPENAI_TIMEOUT_SECONDS must be finite")
    return ChatAPISettings(
        api_key=_require_env("OPENAI_API_KEY"),
        model=_require_env("OPENAI_MODEL"),
        timeout_seconds=timeout,
    )


def _require_env(
    name: str,
) -> str:
    value = os.getenv(
        name
    )

    if value is None:
        raise ConfigurationError(
            f"{name} is not set"
        )

    normalized = value.strip()

    if not normalized:
        raise ConfigurationError(
            f"{name} must not be empty"
        )

    return normalized


def _read_max_retries() -> int:
    raw = os.getenv(
        "OPENAI_MAX_RETRIES",
        "1",
    )

    try:
        value = int(
            raw
        )

    except ValueError as exc:
        raise ConfigurationError(
            "OPENAI_MAX_RETRIES must "
            "be an integer"
        ) from exc

    if value not in {
        1,
        2,
    }:
        raise ConfigurationError(
            "OPENAI_MAX_RETRIES must "
            "be 1 or 2"
        )

    return value


def _read_timeout_seconds() -> float:
    raw = os.getenv(
        "OPENAI_TIMEOUT_SECONDS",
        "120",
    )

    try:
        value = float(
            raw
        )

    except ValueError as exc:
        raise ConfigurationError(
            "OPENAI_TIMEOUT_SECONDS "
            "must be numeric"
        ) from exc

    if value <= 0:
        raise ConfigurationError(
            "OPENAI_TIMEOUT_SECONDS "
            "must be positive"
        )

    return value


@lru_cache
def get_settings() -> Settings:
    """
    Environmentから設定を一度だけ読み込む。

    API keyやmodel名をコードへ
    hard-codeしない。
    """
    load_dotenv()

    return Settings(
        openai_api_key=(
            _require_env(
                "OPENAI_API_KEY"
            )
        ),
        openai_model=(
            _require_env(
                "OPENAI_MODEL"
            )
        ),
        openai_max_retries=(
            _read_max_retries()
        ),
        openai_timeout_seconds=(
            _read_timeout_seconds()
        ),
    )
