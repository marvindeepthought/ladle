"""Builder unit tests for B1 beyond the acceptance tests: helpers, run loop, PTB conversion,
startup wiring. No network: Telegram is faked or never started."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import telegram as ptb
from fastapi.testclient import TestClient

from app import db
from app.bot import poller as bot_poller
from app.bot import telegram as bot_telegram
from app.bot.poller import Poller, is_tamil_script, load_users
from app.bot.telegram import Update, from_ptb

USERS = json.dumps(
    [
        {"user_id": 11, "chat_id": 11, "role": "k", "admin": True, "told_cook": False},
        {"user_id": 22, "chat_id": 22, "role": "w", "admin": False, "told_cook": True},
    ]
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


class Fake:
    def __init__(self, batches: list[list[Update]] | None = None, fail: int = 0) -> None:
        self.batches = batches or []
        self.fail = fail
        self.sent: list[tuple[int, str]] = []
        self.polls = 0

    async def get_updates(self, offset: int | None, timeout: int) -> list[Update]:
        self.polls += 1
        await asyncio.sleep(0)  # a real long poll suspends; without this run() never yields
        if self.fail:
            self.fail -= 1
            raise OSError("synthetic")
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        pass


def test_tamil_detection() -> None:
    assert is_tamil_script("இன்று என்ன சமையல்")
    assert not is_tamil_script("swap thursday dinner to ரசம்")
    assert not is_tamil_script("rasam tomorrow")
    assert not is_tamil_script("123 !!")


def test_load_users_shape() -> None:
    users = load_users(USERS)
    assert set(users) == {11, 22}
    assert users[11].role == "k" and users[11].admin
    for bad in (
        "[]",
        "{}",
        "nope",
        json.dumps(
            [{"user_id": True, "chat_id": 1, "role": "k", "admin": True, "told_cook": True}]
        ),
    ):
        with pytest.raises(ValueError):
            load_users(bad)


def test_voice_and_photo_replies(db_path: Path) -> None:
    sent_at = datetime(2026, 12, 13, tzinfo=UTC)
    batch = [
        Update(1, 11, 11, "private", None, sent_at, voice=True),
        Update(2, 11, 11, "private", None, sent_at, photo=True),
    ]
    fake = Fake([batch])
    asyncio.run(Poller(db_path, fake, load_users(USERS)).poll_once())
    assert fake.sent == [(11, bot_poller.VOICE_REPLY), (11, bot_poller.TEXT_ONLY_REPLY)]
    assert _bot_message_actions(db_path) == ["voice_note", "not_text"]


def _bot_message_actions(path: Path) -> list[str]:
    conn = db.connect(path)
    try:
        rows = conn.execute(
            "SELECT json_extract(payload, '$.action'), json_extract(payload, '$.message_id') "
            "FROM events WHERE type = 'bot_message' ORDER BY rowid"
        ).fetchall()
        ids = {r[0] for r in conn.execute("SELECT id FROM bot_messages")}
    finally:
        conn.close()
    assert all(message_id in ids for _, message_id in rows)
    return [action for action, _ in rows]


def test_tamil_reply_writes_event_and_text_waits_for_b2(db_path: Path) -> None:
    sent_at = datetime(2026, 12, 13, tzinfo=UTC)
    batch = [
        Update(1, 11, 11, "private", "இன்று என்ன சமையல்", sent_at),
        Update(2, 11, 11, "private", "what is for dinner", sent_at),
    ]
    asyncio.run(Poller(db_path, Fake([batch]), load_users(USERS)).poll_once())
    # The plain text message gets its event from B2 once intent picks the action.
    assert _bot_message_actions(db_path) == ["not_english"]


def test_httpx_request_logs_stay_off() -> None:
    import logging

    # A Bot API URL carries the token; httpx logs URLs at INFO.
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def test_version_matches_pyproject() -> None:
    import tomllib

    import app

    data = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert app.__version__ == data["project"]["version"]


def test_run_backs_off_then_stops(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_poller, "_BACKOFF_START_S", 0.01)
    fake = Fake(fail=2)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(Poller(db_path, fake, load_users(USERS)).run(stop, timeout=0))
        while fake.polls < 4:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(go())
    assert fake.polls >= 4  # two failures retried, then normal polls


def _ptb_update(data: dict[str, Any]) -> ptb.Update:
    upd = ptb.Update.de_json(data, None)
    assert upd is not None
    return upd


def test_from_ptb_message_and_callback() -> None:
    chat = {"id": 11, "type": "private"}
    user = {"id": 11, "is_bot": False, "first_name": "x"}
    msg = {"message_id": 5, "date": 1_800_000_000, "chat": chat, "from": user, "text": "hi"}
    got = from_ptb(_ptb_update({"update_id": 9, "message": msg}))
    assert (got.update_id, got.user_id, got.chat_id, got.chat_type, got.text) == (
        9,
        11,
        11,
        "private",
        "hi",
    )
    assert got.sent_at is not None and got.sent_at.tzinfo is not None
    voice = dict(msg, text=None, voice={"file_id": "a", "file_unique_id": "b", "duration": 1})
    del voice["text"]
    assert from_ptb(_ptb_update({"update_id": 10, "message": voice})).voice
    cb = {"id": "q1", "from": user, "chat_instance": "c", "data": "confirm:x", "message": msg}
    got = from_ptb(_ptb_update({"update_id": 11, "callback_query": cb}))
    assert (got.callback_id, got.callback_data, got.chat_id) == ("q1", "confirm:x", 11)


def test_app_starts_no_poller_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main

    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("BOT_USERS", USERS)
    made: list[str] = []
    monkeypatch.setattr(bot_telegram, "PTBClient", lambda token: made.append(token))
    with TestClient(main.app) as client:
        assert client.get("/healthz").status_code == 200
    assert made == []


def test_app_starts_and_stops_poller_with_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import main

    class Client(Fake):
        closed = False

        def __init__(self, token: str) -> None:
            super().__init__()

        async def get_updates(self, offset: int | None, timeout: int) -> list[Update]:
            self.polls += 1
            await asyncio.sleep(3600)  # a long poll that shutdown must cancel
            return []

        async def aclose(self) -> None:
            Client.closed = True

    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    monkeypatch.setenv("BOT_USERS", USERS)
    monkeypatch.setattr(bot_telegram, "PTBClient", Client)
    with TestClient(main.app) as client:
        assert client.get("/healthz").status_code == 200
    assert Client.closed


def test_sent_at_follows_the_dry_run_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a dry run Telegram stamps the real time; the app reads it on the shifted clock, so
    'today', late-message and date-window checks use the fake date (tech-design 6.11)."""
    chat = {"id": 11, "type": "private"}
    user = {"id": 11, "is_bot": False, "first_name": "x"}
    msg = {"message_id": 5, "date": 1_800_000_000, "chat": chat, "from": user, "text": "hi"}
    real = datetime.fromtimestamp(1_800_000_000, UTC)
    monkeypatch.delenv("LADLE_DRY_RUN", raising=False)
    assert from_ptb(_ptb_update({"update_id": 1, "message": msg})).sent_at == real
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "ladle.db"))
    monkeypatch.setenv("LADLE_DRY_RUN", "1")
    (tmp_path / "dryrun.json").write_text('{"offset_s": 86400}')
    got = from_ptb(_ptb_update({"update_id": 2, "message": msg})).sent_at
    assert got == real + timedelta(days=1)
