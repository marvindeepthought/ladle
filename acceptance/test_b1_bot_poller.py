"""B1 Bot poller and allow-list (GitHub issue #21, specs/issues.md B1).

Criteria (prd 12, tech-design 16.4):
    B1  a message from a user ID not on the allow-list, or from a group chat, gets no reply,
        no model call, and no stored text (G3 is the same check, tech-design 16.4).
    G8  a message in Tamil script -> "please type in English" (the contract's ENGLISH_PLEASE).
    G7  (parser part) a 5,000-character message is cut to 1,000 characters with a note before
        any model call (B2 makes the one model call; not tested here).

Interface contract: specs/tech-design.md 8.1. These tests use only the names it lists:
`app.bot.telegram.Update`, the `TelegramClient` protocol (`get_updates`, `send_message`,
`answer_callback`), `app.bot.poller.BotUser`, `load_users`, `Poller` (`poll_once`, `dropped`,
`on_text`, `on_callback`), `Incoming`, the reply constants `ENGLISH_PLEASE`, `CUT_NOTE`,
`MAX_TEXT_CHARS`, and the tables `bot_messages` and `bot_offset` (tech-design 4).

Test-author choices where the contract is open (stated so a reviewer can check them):
- Module of the constants and `Incoming`: the contract names them in the poller's section
  without a module; the tests import them from `app.bot.poller`, next to `Poller`.
- "No model call": the poller never calls a model itself (8.1); the model is reached only
  through `on_text` (B2 plugs intent in there). So "no model call" is checked as "the text
  handler was not called", and the callback handler for button taps.
- Handlers: the contract does not say whether `on_text` / `on_callback` are awaited. The fake
  handlers return an object that can be awaited or ignored, so either works.
- Database: built by booting the F1 app (`app.main.app` with LADLE_DB_PATH on a temp file),
  as acceptance/test_f3_llm.py does; the poller expects a migrated database (8.1).
  TELEGRAM_BOT_TOKEN and BOT_USERS are unset, so the app starts no poller of its own.
- `bot_messages.role` is not asserted: the contract does not fix its values.
- "No stored text" is checked across every table, not only `bot_messages`.

Every Telegram call goes to a fake client that records calls; no network (the H7 plugin
would fail the run). All IDs and texts below are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"

# Synthetic allow-list: user and chat IDs are invented. W's chat differs from its user ID so
# the chat check is tested against the stored chat ID, not the user ID.
K_USER, K_CHAT = 7_100_000_001, 7_100_000_001
W_USER, W_CHAT = 7_100_000_002, 7_200_000_002
STRANGER = 7_300_000_003
GROUP_CHAT = -1_009_900_000_044
OTHER_CHAT = 7_400_000_004

BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

SENT_AT = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)
TAMIL_TEXT = "இன்று என்ன சமையல்"  # synthetic: "what's cooking today"
MIXED_TEXT = "swap thursday dinner to ரசம்"  # tech-design 8.1 step 5: passed on


# --------------------------------------------------------------------------- fakes


class _Done:
    """Return value of the fake handlers: awaitable, and harmless if ignored."""

    def __await__(self) -> Generator[Any, None, None]:
        return iter(())


@dataclass
class FakeTelegram:
    """Fake TelegramClient (tech-design 8.1): queued batches, every call recorded."""

    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)
    offsets: list[int | None] = field(default_factory=list)
    on_send: Any = None

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        self.offsets.append(offset)
        self.calls.append(("get_updates", offset))
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        if self.on_send is not None:
            self.on_send(chat_id, text)
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    def sent(self) -> list[tuple[int, str]]:
        return [args for name, args in self.calls if name == "send_message"]

    def answered(self) -> list[str]:
        return [args for name, args in self.calls if name == "answer_callback"]


@dataclass
class Recorder:
    """Fake on_text / on_callback handler. Records what it got and what was sent before."""

    client: FakeTelegram
    got: list[Any] = field(default_factory=list)
    sent_before: list[list[tuple[int, str]]] = field(default_factory=list)
    raise_on: set[int] = field(default_factory=set)

    def __call__(self, *args: Any) -> _Done:
        self.got.append(args[0] if len(args) == 1 else args)
        self.sent_before.append(list(self.client.sent()))
        update_id = getattr(args[0], "update_id", None)
        if update_id in self.raise_on:
            raise RuntimeError("synthetic handler failure")
        return _Done()


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    telegram: Any
    poller_mod: Any
    db_path: Path

    def users(self) -> dict[int, Any]:
        users: dict[int, Any] = self.poller_mod.load_users(BOT_USERS_RAW)
        return users

    def update(self, update_id: int, **kw: Any) -> Any:
        base: dict[str, Any] = {
            "update_id": update_id,
            "user_id": K_USER,
            "chat_id": K_CHAT,
            "chat_type": "private",
            "text": "what is for dinner today",
            "sent_at": SENT_AT,
        }
        base.update(kw)
        return self.telegram.Update(**base)

    def poller(self, client: FakeTelegram, *, on_text: Any = None, on_callback: Any = None) -> Any:
        return self.poller_mod.Poller(
            self.db_path, client, self.users(), on_text=on_text, on_callback=on_callback
        )

    def rows(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM bot_messages ORDER BY id")]

    def last_offset(self) -> int | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT last_update_id FROM bot_offset").fetchone()
        return None if row is None else int(row[0])

    def cells(self) -> list[tuple[str, str, object]]:
        """Every (table, column, value) in the database, for 'nothing stored' checks."""
        out: list[tuple[str, str, object]] = []
        with sqlite3.connect(self.db_path) as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                cur = conn.execute(f'SELECT * FROM "{table}"')  # noqa: S608 (names from schema)
                cols = [d[0] for d in cur.description]
                for row in cur:
                    out.extend((table, c, v) for c, v in zip(cols, row, strict=True))
        return out


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        main = importlib.import_module("app.main")
        from fastapi.testclient import TestClient

        with TestClient(main.app):
            pass  # startup applies every migration, F4's bot tables included
    except ImportError as exc:
        pytest.fail(f"B1: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    try:
        telegram = importlib.import_module("app.bot.telegram")
        poller_mod = importlib.import_module("app.bot.poller")
    except ImportError as exc:
        pytest.fail(f"B1: the bot poller does not exist yet (tech-design 8.1): {exc!r}")
    return Env(telegram, poller_mod, db_path)


def _poll(poller: Any) -> int:
    fetched: int = asyncio.run(poller.poll_once(timeout=0))
    return fetched


def _assert_text_not_stored(env: Env, marker: str) -> None:
    hits = [(t, c) for t, c, v in env.cells() if isinstance(v, str) and marker in v]
    assert not hits, f"dropped text was stored in {hits}"


# --------------------------------------------------------------------------- B1 / G3


STRANGER_CASES = {
    "unknown_user": {"user_id": STRANGER, "chat_id": STRANGER},
    "allowed_user_in_group": {"chat_id": GROUP_CHAT, "chat_type": "group"},
    "allowed_user_in_supergroup": {"chat_id": GROUP_CHAT, "chat_type": "supergroup"},
    "channel_post": {"user_id": None, "chat_id": GROUP_CHAT, "chat_type": "channel"},
    "allowed_user_wrong_private_chat": {"chat_id": OTHER_CHAT},
    "w_user_in_k_chat": {"user_id": W_USER, "chat_id": K_CHAT},
    "no_user": {"user_id": None},
}


@pytest.mark.parametrize("case", sorted(STRANGER_CASES))
def test_b1_stranger_or_group_message_gets_nothing(env: Env, case: str) -> None:
    marker = f"zzb1marker{case}"
    client = FakeTelegram(
        batches=[[env.update(41, text=f"plan {marker} for friday", **STRANGER_CASES[case])]]
    )
    on_text = Recorder(client)
    on_callback = Recorder(client)
    poller = env.poller(client, on_text=on_text, on_callback=on_callback)

    assert _poll(poller) == 1
    assert client.sent() == [], "B1: a dropped update got a reply"
    assert client.answered() == [], "B1: a dropped update got a callback answer"
    assert on_text.got == [] and on_callback.got == [], "B1: handler (model path) was called"
    assert env.rows() == [], "B1: a dropped update wrote a bot_messages row"
    _assert_text_not_stored(env, marker)
    assert poller.dropped == 1, "B1: a dropped update must be counted"
    assert env.last_offset() == 41, "8.1 step 8: the offset is saved for dropped updates too"


@pytest.mark.parametrize(
    "where",
    [
        {"user_id": STRANGER, "chat_id": STRANGER},
        {"chat_id": GROUP_CHAT, "chat_type": "group"},
        {"chat_id": OTHER_CHAT},
    ],
    ids=["stranger", "group", "wrong_chat"],
)
def test_b1_stranger_button_tap_is_not_answered(env: Env, where: dict[str, Any]) -> None:
    client = FakeTelegram(
        batches=[
            [env.update(42, text=None, callback_id="cbq-b1-1", callback_data="confirm:x", **where)]
        ]
    )
    on_text = Recorder(client)
    on_callback = Recorder(client)
    poller = env.poller(client, on_text=on_text, on_callback=on_callback)

    _poll(poller)
    assert client.answered() == [], "B1: a stranger's button tap was answered"
    assert client.sent() == [], "B1: a stranger's button tap got a reply"
    assert on_callback.got == [] and on_text.got == [], "B1: a stranger's tap reached a handler"
    assert env.rows() == []
    assert poller.dropped == 1


def test_b1_allowed_user_private_chat_is_passed_on(env: Env) -> None:
    """Control for the drop tests: the same message from an allowed user in their own chat."""
    client = FakeTelegram(
        batches=[
            [
                env.update(50, text="what is for dinner today"),
                env.update(51, user_id=W_USER, chat_id=W_CHAT, text="skip saturday lunch"),
            ]
        ]
    )
    on_text = Recorder(client)
    poller = env.poller(client, on_text=on_text)

    assert _poll(poller) == 2
    assert poller.dropped == 0
    assert client.sent() == [], "8.1 step 7: the poller itself sends nothing for plain text"
    rows = env.rows()
    assert [(r["update_id"], r["text"]) for r in rows] == [
        (50, "what is for dinner today"),
        (51, "skip saturday lunch"),
    ]
    assert all(r["action"] is None for r in rows)
    assert len(on_text.got) == 2
    first, second = on_text.got
    assert isinstance(first, env.poller_mod.Incoming)
    assert (first.update_id, first.text, first.truncated) == (50, "what is for dinner today", False)
    assert first.bot_message_id == rows[0]["id"]
    assert first.sent_at == SENT_AT
    assert (first.user.role, second.user.role) == ("k", "w")
    assert env.last_offset() == 51


def test_b1_allowed_button_tap_is_answered_then_handled(env: Env) -> None:
    client = FakeTelegram(
        batches=[[env.update(60, text=None, callback_id="cbq-b1-2", callback_data="confirm:y")]]
    )
    on_callback = Recorder(client)
    on_text = Recorder(client)
    poller = env.poller(client, on_text=on_text, on_callback=on_callback)

    _poll(poller)
    assert client.answered() == ["cbq-b1-2"]
    assert len(on_callback.got) == 1
    user, data = on_callback.got[0]
    assert (user.role, data) == ("k", "confirm:y")
    assert on_text.got == []
    assert env.rows() == [], "8.1 step 3: a button tap stores no row"


def test_b1_ids_never_stored(env: Env) -> None:
    """prd 8.6 / 8.1: user and chat IDs stay in memory, never in the database."""
    client = FakeTelegram(
        batches=[
            [
                env.update(70, text="what is for lunch"),
                env.update(71, user_id=W_USER, chat_id=W_CHAT, text="list please"),
                env.update(72, user_id=STRANGER, chat_id=STRANGER, text="hello"),
            ]
        ]
    )
    poller = env.poller(client, on_text=Recorder(client))
    _poll(poller)
    ids = {str(i) for i in (K_USER, K_CHAT, W_USER, W_CHAT, STRANGER)}
    hits = [(t, c) for t, c, v in env.cells() if v is not None and any(i in str(v) for i in ids)]
    assert not hits, f"B1: a Telegram ID was stored in {hits}"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        json.dumps([{"user_id": 1, "chat_id": 1, "role": "k", "admin": True}]),
        json.dumps(
            [{"user_id": 1, "chat_id": 1, "role": "k", "admin": True, "told_cook": 1, "x": 1}]
        ),
        json.dumps([{"user_id": 1, "chat_id": 1, "role": "z", "admin": True, "told_cook": 1}]),
        json.dumps(
            [
                {"user_id": 1, "chat_id": 1, "role": "k", "admin": True, "told_cook": True},
                {"user_id": 1, "chat_id": 2, "role": "w", "admin": False, "told_cook": True},
            ]
        ),
        json.dumps(
            [
                {"user_id": 1, "chat_id": 1, "role": "k", "admin": True, "told_cook": True},
                {"user_id": 2, "chat_id": 2, "role": "k", "admin": False, "told_cook": True},
            ]
        ),
        json.dumps(
            [
                {"user_id": i, "chat_id": i, "role": r, "admin": False, "told_cook": True}
                for i, r in ((1, "k"), (2, "w"), (3, "w"))
            ]
        ),
    ],
    ids=[
        "bad_json",
        "empty",
        "missing_key",
        "extra_key",
        "bad_role",
        "repeated_user",
        "repeated_role",
        "three_users",
    ],
)
def test_b1_allow_list_rejects_bad_secret(env: Env, raw: str) -> None:
    with pytest.raises(ValueError) as info:
        env.poller_mod.load_users(raw)
    if len(raw) > 2:
        assert raw not in str(info.value), "8.1: load_users must not echo the secret"


def test_b1_allow_list_loads(env: Env) -> None:
    users = env.users()
    assert set(users) == {K_USER, W_USER}
    k, w = users[K_USER], users[W_USER]
    assert (k.user_id, k.chat_id, k.role, k.admin) == (K_USER, K_CHAT, "k", True)
    assert (w.user_id, w.chat_id, w.role, w.admin) == (W_USER, W_CHAT, "w", False)


# --------------------------------------------------------------------------- offset / replay


def test_b1_offset_saved_and_next_fetch_uses_last_plus_one(env: Env) -> None:
    client = FakeTelegram(
        batches=[
            [
                env.update(100, text="today"),
                env.update(101, user_id=STRANGER, chat_id=STRANGER),
            ],
            [],
        ]
    )
    poller = env.poller(client, on_text=Recorder(client))
    _poll(poller)
    _poll(poller)
    assert client.offsets == [None, 102], "8.1: first fetch None, then last_update_id + 1"
    assert env.last_offset() == 101

    # A fresh poller (after a restart) reads the saved offset.
    client2 = FakeTelegram()
    _poll(env.poller(client2, on_text=Recorder(client2)))
    assert client2.offsets == [102]


def test_b1_replayed_update_is_skipped(env: Env) -> None:
    first = FakeTelegram(batches=[[env.update(200, text="tomorrow")]])
    on_text = Recorder(first)
    _poll(env.poller(first, on_text=on_text))
    assert len(on_text.got) == 1

    replay = FakeTelegram(batches=[[env.update(200, text="tomorrow")]])
    on_text2 = Recorder(replay)
    _poll(env.poller(replay, on_text=on_text2))
    assert on_text2.got == [], "8.1 step 2: a replayed update_id must not reach the handler"
    assert replay.sent() == []
    assert len(env.rows()) == 1


def test_b1_handler_error_does_not_jam_queue(env: Env) -> None:
    client = FakeTelegram(batches=[[env.update(300, text="first"), env.update(301, text="second")]])
    on_text = Recorder(client, raise_on={300})
    poller = env.poller(client, on_text=on_text)
    _poll(poller)
    assert [i.update_id for i in on_text.got] == [300, 301]
    assert env.last_offset() == 301


# --------------------------------------------------------------------------- G8


def test_g8_tamil_script_gets_english_please(env: Env) -> None:
    please = env.poller_mod.ENGLISH_PLEASE
    assert isinstance(please, str) and "english" in please.lower()
    client = FakeTelegram(batches=[[env.update(400, text=TAMIL_TEXT)]])
    on_text = Recorder(client)
    poller = env.poller(client, on_text=on_text)

    _poll(poller)
    assert client.sent() == [(K_CHAT, please)], "G8: Tamil-script text must get ENGLISH_PLEASE"
    assert on_text.got == [], "G8: Tamil-script text must not reach the handler (model)"
    rows = env.rows()
    assert [(r["update_id"], r["text"]) for r in rows] == [(400, TAMIL_TEXT)], (
        "8.1 step 5: the row is stored"
    )
    assert env.last_offset() == 400


def test_g8_mixed_text_with_english_letters_is_passed_on(env: Env) -> None:
    client = FakeTelegram(
        batches=[[env.update(401, user_id=W_USER, chat_id=W_CHAT, text=MIXED_TEXT)]]
    )
    on_text = Recorder(client)
    _poll(env.poller(client, on_text=on_text))
    assert client.sent() == [], "G8: mixed text with more Latin letters is not refused"
    assert [i.text for i in on_text.got] == [MIXED_TEXT]


# --------------------------------------------------------------------------- G7 (parser part)


def test_g7_long_message_cut_to_1000_with_note_before_handler(env: Env) -> None:
    mod = env.poller_mod
    assert mod.MAX_TEXT_CHARS == 1000
    long_text = ("swap thursday dinner to rasam and keep friday lunch as it is. " * 100)[:5000]
    assert len(long_text) == 5000

    client = FakeTelegram(batches=[[env.update(500, text=long_text)]])
    rows_at_note: list[int] = []

    def on_send(chat_id: int, text: str) -> None:
        if text == mod.CUT_NOTE:
            rows_at_note.append(len(env.rows()))

    client.on_send = on_send
    on_text = Recorder(client)
    _poll(env.poller(client, on_text=on_text))

    assert client.sent() == [(K_CHAT, mod.CUT_NOTE)], "G7: exactly one note, to the sender"
    assert rows_at_note == [0], "8.1 step 6: the note is sent before anything else happens"
    assert len(on_text.got) == 1, "G7: the cut text still goes on to the handler"
    assert on_text.sent_before[0] == [(K_CHAT, mod.CUT_NOTE)], (
        "G7: the note must be sent before the handler (model call) runs"
    )
    incoming = on_text.got[0]
    assert incoming.text == long_text[:1000]
    assert incoming.truncated is True
    assert [r["text"] for r in env.rows()] == [long_text[:1000]], "G7: the row holds the cut text"


def test_g7_message_of_exactly_1000_is_not_cut(env: Env) -> None:
    text = ("plan rasam on monday " * 60)[:1000]
    client = FakeTelegram(batches=[[env.update(501, text=text)]])
    on_text = Recorder(client)
    _poll(env.poller(client, on_text=on_text))
    assert client.sent() == []
    assert [(i.text, i.truncated) for i in on_text.got] == [(text, False)]
