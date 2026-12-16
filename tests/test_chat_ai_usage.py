from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ai import chat_advice
from config import ChatAPISettings, ChatLimits, ConfigurationError, get_chat_limits
from db.connection import connect
from domain.time_rules import JST
from repositories import chat_ai_usage_repository
from repositories.participant_repository import ParticipantRepository
from scripts.migrate import run_migrations

_USER = "usage-user"
_OTHER = "other-user"
_LIMITS = ChatLimits()


@pytest.fixture
def advice(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    run_migrations(path)
    clock = [datetime(2026, 12, 15, 23, 50, 0, 654321, tzinfo=JST)]
    participants = ParticipantRepository(path)
    participants.create(_USER, clock[0])
    participants.create(_OTHER, clock[0])
    monkeypatch.setattr(chat_ai_usage_repository, "now_jst", lambda: clock[0])
    monkeypatch.setattr(
        chat_advice,
        "get_chat_api_settings",
        lambda: ChatAPISettings("test", "test-model", 3),
    )
    client = MagicMock()
    api = client.return_value.__enter__.return_value.responses.create
    api.return_value = SimpleNamespace(
        status="completed",
        output_text="5分だけ始めてみよう。",
        usage=SimpleNamespace(input_tokens=52, output_tokens=0),
    )
    monkeypatch.setattr(chat_advice, "OpenAI", client)

    def send(submission, *, user=_USER, limits=_LIMITS):
        return chat_advice.request_advice(
            db_path=path,
            participant_id=user,
            submission_id=str(submission),
            question="今日の予定をどう進めればいい？",
            facts={"予定の件数": 1},
            limits=limits,
        )

    return path, clock, client, api, send


def test_sixth_request_and_exact_rolling_boundary(advice):
    _, clock, _, api, send = advice
    for submission in range(5):
        assert send(submission) == "5分だけ始めてみよう。"
    assert "少し待って" in send(5)
    clock[0] += timedelta(seconds=60, microseconds=-1)
    assert "少し待って" in send(5)
    assert api.call_count == 5
    clock[0] += timedelta(microseconds=1)
    assert send(5) == "5分だけ始めてみよう。"
    assert api.call_count == 6


def test_daily_limit_resets_at_jst_midnight_but_minute_limit_remains(advice):
    path, clock, _, api, send = advice
    midnight = datetime(2026, 12, 16, tzinfo=JST)
    for minute in range(8):
        if minute == 7:
            clock[0] = midnight - timedelta(microseconds=1)
        for offset in range(5):
            assert send(minute * 5 + offset) == "5分だけ始めてみよう。"
        if minute < 7:
            clock[0] += timedelta(seconds=60)
    assert "あしたまた" in send(40)
    assert api.call_count == 40
    clock[0] = midnight
    assert "少し待って" in send(40)
    assert api.call_count == 40
    assert send(40, user=_OTHER) == "5分だけ始めてみよう。"
    clock[0] += timedelta(seconds=60)
    assert send(40) == "5分だけ始めてみよう。"
    assert api.call_count == 42
    with connect(path) as conn:
        counts = conn.execute(
            """
            SELECT date(reserved_at, '+9 hours'), COUNT(*)
            FROM chat_ai_usage GROUP BY 1 ORDER BY 1
            """
        ).fetchall()
        assert [tuple(row) for row in counts] == [("2026-12-15", 40), ("2026-12-16", 2)]


def test_parallel_sends_can_only_use_last_slot_once(advice):
    path, _, _, api, send = advice
    limits = ChatLimits(per_minute=1)
    barrier = Barrier(3)

    def concurrent_send(submission, user):
        barrier.wait(timeout=5)
        return send(submission, user=user, limits=limits)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [
            pool.submit(concurrent_send, submission, user)
            for submission, user in [(0, _USER), (1, _USER), (0, _OTHER)]
        ]
        first, second, other = [result.result(timeout=10) for result in results]
    assert sum(answer == "5分だけ始めてみよう。" for answer in [first, second]) == 1
    assert any("少し待って" in answer for answer in [first, second])
    assert other == "5分だけ始めてみよう。"
    assert api.call_count == 2
    with connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_ai_usage").fetchone()[0] == 2


def test_incomplete_empty_and_missing_token_usage_are_counted(advice):
    path, _, _, api, send = advice
    assert send(0) == "5分だけ始めてみよう。"
    api.return_value = SimpleNamespace(
        status="incomplete", output_text="未完の文", usage=None
    )
    assert "返事を表示できなかった" in send(1)
    api.return_value = SimpleNamespace(status="completed", output_text=" ", usage=None)
    assert "返事を表示できなかった" in send(2)
    assert api.call_count == 3
    stats_sql = Path("README.md").read_text().split("```sql\n")[1].split("```")[0]
    with connect(path) as conn:
        stats = conn.execute(stats_sql).fetchall()
        assert [tuple(row)[1:] for row in stats] == [
            ("empty", 1, None, None, 1, 1),
            ("incomplete", 1, None, None, 1, 1),
            ("succeeded", 1, 52, 0, 0, 0),
        ]
        assert {
            row["name"] for row in conn.execute("PRAGMA table_info(chat_ai_usage)")
        } == {
            "id",
            "participant_id",
            "submission_id",
            "reserved_at",
            "reserved_microsecond",
            "status",
            "input_tokens",
            "output_tokens",
        }


def test_client_and_reservation_failures_never_send(advice):
    path, _, client, api, send = advice
    client.side_effect = RuntimeError("client initialization error")
    assert send(0) == chat_advice.UNAVAILABLE
    with connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_ai_usage").fetchone()[0] == 0
        conn.execute("DROP TABLE chat_ai_usage")
    client.side_effect = None
    assert "回数を確認できない" in send(0)
    api.assert_not_called()


def test_chat_limits_configurable_without_loading_openai_credentials(monkeypatch):
    get_chat_limits.cache_clear()
    monkeypatch.setenv("CHAT_AI_DAILY_LIMIT", "50")
    monkeypatch.setenv("CHAT_AI_PER_MINUTE_LIMIT", "7")
    monkeypatch.setenv("CHAT_INPUT_MAX_CHARS", "2100")
    monkeypatch.setenv("CHAT_AI_MAX_BODY_BYTES", "9000")
    monkeypatch.setenv("CHAT_AI_MAX_OUTPUT_TOKENS", "1000")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    try:
        assert get_chat_limits() == ChatLimits(50, 7, 2100, 9000, 1000)
        get_chat_limits.cache_clear()
        monkeypatch.setenv("CHAT_AI_MAX_OUTPUT_TOKENS", "15")
        with pytest.raises(ConfigurationError):
            get_chat_limits()
    finally:
        get_chat_limits.cache_clear()
