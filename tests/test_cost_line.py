"""Unit tests for B7's builder choices (tech-design 7.3).

acceptance/test_b7_weekly_cost_line.py covers the contract; these cover what it leaves out:
every known purpose is in a group, the loop sends and stops, a loop round that raises keeps
looping, a line is sent once even when the slot's Monday catch-up follows a Sunday send, and
the app starts the loop beside the poller.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app import clock as app_clock
from app import cost_line, db, llm
from app.bot import poller as bot_poller

IST = timezone(timedelta(hours=5, minutes=30))
USERS_RAW = json.dumps(
    [
        {"user_id": 101, "chat_id": 101, "role": "k", "admin": True, "told_cook": False},
        {"user_id": 102, "chat_id": 202, "role": "w", "admin": False, "told_cook": True},
    ]
)
SUNDAY = datetime(2026, 12, 20, 21, 35, tzinfo=IST)


class Fake:
    def __init__(self) -> None:
        self.sends: list[tuple[int, str]] = []

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sends.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        return None


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def _runs(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(
            conn.execute("SELECT COUNT(*) FROM runs WHERE kind = 'cost_weekly'").fetchone()[0]
        )
    finally:
        conn.close()


def test_every_known_purpose_is_in_a_group() -> None:
    grouped = [p for purposes in cost_line.GROUPS.values() for p in purposes]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) == set(llm.PURPOSES)
    assert cost_line.OTHER not in cost_line.GROUPS


def test_sunday_send_then_monday_catch_up_sends_once(db_path: Path) -> None:
    users = bot_poller.load_users(USERS_RAW)
    client = Fake()
    with app_clock.frozen(SUNDAY):
        assert asyncio.run(cost_line.send_due(db_path, client, users)) == 1
    with app_clock.frozen(SUNDAY + timedelta(hours=10)):  # Monday 07:35
        assert asyncio.run(cost_line.send_due(db_path, client, users)) == 0
    ((chat, text),) = client.sends
    line, _, health = text.partition("\n\n")
    assert chat == 101
    assert line == (
        "Ladle this week: $0.00 (bot $0.00, planner $0.00, intake $0.00). Month: $0.00 of $14."
    )
    assert health.startswith("Health: ")  # M3
    assert _runs(db_path) == 1


def test_next_week_is_sent_again(db_path: Path) -> None:
    users = bot_poller.load_users(USERS_RAW)
    client = Fake()
    for at in (SUNDAY, SUNDAY + timedelta(days=7)):
        with app_clock.frozen(at):
            asyncio.run(cost_line.send_due(db_path, client, users))
    assert len(client.sends) == 2
    assert _runs(db_path) == 2


def test_run_loop_sends_and_stops(db_path: Path) -> None:
    users = bot_poller.load_users(USERS_RAW)
    client = Fake()

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(cost_line.run_loop(db_path, client, users, stop, every_s=60))
        for _ in range(100):
            if client.sends:
                break
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, 5)

    with app_clock.frozen(SUNDAY):
        asyncio.run(go())
    assert [chat for chat, _ in client.sends] == [101]


def test_run_loop_survives_a_failing_round(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    users = bot_poller.load_users(USERS_RAW)
    calls = 0

    async def boom(*_: object) -> int:
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cost_line, "send_due", boom)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(cost_line.run_loop(db_path, Fake(), users, stop, every_s=0.01))
        for _ in range(100):
            if calls >= 2:
                break
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert calls >= 2
    assert "OperationalError" in caplog.text
    assert "database is locked" not in caplog.text


def test_app_starts_the_cost_loop_beside_the_poller() -> None:
    source = Path(__file__).resolve().parents[1].joinpath("app", "main.py").read_text()
    assert "cost_line.run_loop(path, client, users, stop)" in source
