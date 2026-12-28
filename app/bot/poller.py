"""Bot poller and allow-list (issue B1; contract in tech-design 8.1).

Long-polls Telegram, drops every update that isn't from an allowed user in their own private
chat (counted only: no reply, no handler, nothing stored), stores allowed messages in
`bot_messages`, and hands text to `on_text` (B2 plugs intent in there). The offset is saved
after each update, so a restart neither loses nor repeats updates.

Telegram user and chat IDs live only in memory (from the BOT_USERS secret); they are never
written to the database, events or logs (prd 8.6). Logs carry exception types only, never
message text or IDs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from app import __version__, clock, db, events
from app.bot.telegram import TelegramClient, Update

log = logging.getLogger(__name__)
# The stored-error area of a message, tap, bill photo or Plan now that ended in an error: what the
# alert `bot_failing` counts (tech-design 11.2). A failed poll is not in it; a reply that
# fails while its message is handled is.
update_log = logging.getLogger("app.bot.update")

MAX_TEXT_CHARS = 1000
CUT_NOTE = "That message was long, so I read only the first 1,000 characters."
ENGLISH_PLEASE = 'Please type in English. Dish names in English letters are fine, like "rasam".'
VOICE_REPLY = "I can't hear voice notes yet, please type."
TEXT_ONLY_REPLY = "I can only read typed messages for now."

# `bot_message` event actions for messages the poller answers itself, with no model call.
ACTION_NOT_ENGLISH = "not_english"
ACTION_VOICE = "voice_note"
ACTION_NOT_TEXT = "not_text"
ACTION_BILL_PHOTO = "bill_photo"  # I3: handed to `on_photo` (tech-design 6.7)

_USER_KEYS = frozenset({"user_id", "chat_id", "role", "admin", "told_cook"})
_TAMIL = range(0x0B80, 0x0C00)
_BACKOFF_START_S = 1.0
_BACKOFF_MAX_S = 60.0


@dataclass(frozen=True)
class BotUser:
    user_id: int
    chat_id: int
    role: Literal["k", "w"]
    admin: bool
    told_cook: bool


@dataclass(frozen=True)
class Incoming:
    update_id: int
    bot_message_id: int
    user: BotUser
    text: str
    truncated: bool
    sent_at: datetime | None


@dataclass(frozen=True)
class PhotoIncoming:
    """A photo from an allowed user (I3, tech-design 6.7); its bot_messages row is stored."""

    update_id: int
    bot_message_id: int
    user: BotUser
    file_id: str
    file_size: int | None
    mime_type: str | None
    sent_at: datetime | None


TextHandler = Callable[[Incoming], Awaitable[None]]
PhotoHandler = Callable[[PhotoIncoming], Awaitable[None]]
CallbackHandler = Callable[[BotUser, str | None], Awaitable[None]]


def load_users(raw: str) -> dict[int, BotUser]:
    """Parse the BOT_USERS secret. Errors never echo the value (it holds Telegram IDs)."""
    try:
        data: Any = json.loads(raw)
    except ValueError:
        raise ValueError("BOT_USERS: not JSON") from None
    if not isinstance(data, list) or not 1 <= len(data) <= 2:
        raise ValueError("BOT_USERS: must be a list of 1 or 2 users")
    users: dict[int, BotUser] = {}
    roles: set[str] = set()
    for index, item in enumerate(data):
        if not isinstance(item, dict) or set(item) != _USER_KEYS:
            raise ValueError(f"BOT_USERS[{index}]: keys must be exactly {sorted(_USER_KEYS)}")
        for key in ("user_id", "chat_id"):
            if type(item[key]) is not int:
                raise ValueError(f"BOT_USERS[{index}].{key}: must be an integer")
        for key in ("admin", "told_cook"):
            if type(item[key]) is not bool:
                raise ValueError(f"BOT_USERS[{index}].{key}: must be true or false")
        role = item["role"]
        if role not in ("k", "w"):
            raise ValueError(f"BOT_USERS[{index}].role: must be k or w")
        if item["user_id"] in users or role in roles:
            raise ValueError(f"BOT_USERS[{index}]: repeated user or role")
        roles.add(role)
        users[item["user_id"]] = BotUser(
            user_id=item["user_id"],
            chat_id=item["chat_id"],
            role=role,
            admin=item["admin"],
            told_cook=item["told_cook"],
        )
    return users


def is_tamil_script(text: str) -> bool:
    """True when Tamil-script letters outnumber Latin letters (G8; tech-design 8.1 step 5)."""
    tamil = sum(1 for c in text if ord(c) in _TAMIL and c.isalpha())
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    return tamil > latin


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class Poller:
    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        users: dict[int, BotUser],
        *,
        on_text: TextHandler | None = None,
        on_callback: CallbackHandler | None = None,
        on_photo: PhotoHandler | None = None,
    ) -> None:
        self.db_path = db_path
        self.on_photo = on_photo
        self.client = client
        self.users = dict(users)
        self.on_text = on_text
        self.on_callback = on_callback
        self.dropped = 0
        # The last get_updates that returned (/alive, tech-design 11.5); in memory only.
        self.reached_at: datetime | None = None

    # ------------------------------------------------------------------ storage

    def _connect(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    def _last_offset(self) -> int | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT last_update_id FROM bot_offset WHERE id = 1").fetchone()
        finally:
            conn.close()
        return None if row is None else int(row[0])

    def _save_offset(self, update_id: int) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO bot_offset (id, last_update_id) VALUES (1, ?) "
                    "ON CONFLICT (id) DO UPDATE SET last_update_id = excluded.last_update_id "
                    "WHERE excluded.last_update_id > bot_offset.last_update_id",
                    (update_id,),
                )
        finally:
            conn.close()

    def _seen(self, update_id: int) -> bool:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM bot_messages WHERE update_id = ?", (update_id,)
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    def _store(self, update: Update, user: BotUser, text: str | None, action: str | None) -> int:
        """Store the message row. When the poller answers it itself (`action` set), its
        `bot_message` event goes in the same transaction; otherwise B2 writes the event once
        intent has chosen the action (tech-design 8.1)."""
        received = clock.now()
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO bot_messages (update_id, role, text, sent_at, received_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (update.update_id, user.role, text, _iso(update.sent_at), _iso(received)),
                )
                row_id = cur.lastrowid
                if row_id is None:  # an INSERT always sets it
                    raise RuntimeError("bot_messages insert gave no row id")
                if action is not None:
                    events.record(
                        conn,
                        {
                            "event_id": str(uuid.uuid4()),
                            "type": "bot_message",
                            "device_role": "household",
                            "app_version": __version__,
                            "device_ts": received.isoformat(timespec="milliseconds"),
                            "payload": {
                                "message_id": row_id,
                                "user_role": user.role,
                                "action": action,
                                "fields_ok": False,
                                "model_ok": False,
                                "clarify_turn": 0,
                                "cost_usd": 0,
                            },
                        },
                    )
        finally:
            conn.close()
        return row_id

    # ------------------------------------------------------------------ handling

    def _allowed(self, update: Update) -> BotUser | None:
        if update.user_id is None:
            return None
        user = self.users.get(update.user_id)
        if user is None or update.chat_type != "private" or update.chat_id != user.chat_id:
            return None
        return user

    async def _handle(self, update: Update) -> None:
        user = self._allowed(update)
        if user is None:
            self.dropped += 1
            return
        if self._seen(update.update_id):
            return
        if update.callback_id is not None:
            await self.client.answer_callback(update.callback_id)
            if self.on_callback is not None:
                await self.on_callback(user, update.callback_data)
            return
        if update.text is None:
            if update.photo and update.file_id is not None and self.on_photo is not None:
                row_id = self._store(update, user, None, ACTION_BILL_PHOTO)
                await self.on_photo(
                    PhotoIncoming(
                        update_id=update.update_id,
                        bot_message_id=row_id,
                        user=user,
                        file_id=update.file_id,
                        file_size=update.file_size,
                        mime_type=update.mime_type,
                        sent_at=update.sent_at,
                    )
                )
            elif update.voice:
                self._store(update, user, None, ACTION_VOICE)
                await self.client.send_message(user.chat_id, VOICE_REPLY)
            else:
                self._store(update, user, None, ACTION_NOT_TEXT)
                await self.client.send_message(user.chat_id, TEXT_ONLY_REPLY)
            return
        text = update.text
        truncated = len(text) > MAX_TEXT_CHARS
        if truncated:
            text = text[:MAX_TEXT_CHARS]
        if is_tamil_script(text):
            self._store(update, user, text, ACTION_NOT_ENGLISH)
            await self.client.send_message(user.chat_id, ENGLISH_PLEASE)
            return
        if truncated:
            await self.client.send_message(user.chat_id, CUT_NOTE)
        row_id = self._store(update, user, text, None)
        if self.on_text is not None:
            await self.on_text(
                Incoming(
                    update_id=update.update_id,
                    bot_message_id=row_id,
                    user=user,
                    text=text,
                    truncated=truncated,
                    sent_at=update.sent_at,
                )
            )

    async def poll_once(self, timeout: int = 50) -> int:
        """Fetch one batch and handle each update in order; returns how many were fetched."""
        last = self._last_offset()
        updates = await self.client.get_updates(None if last is None else last + 1, timeout)
        self.reached_at = clock.now()  # before handling: a slow update isn't a lost Telegram
        for update in updates:
            try:
                await self._handle(update)
            except Exception as exc:  # one bad update must not jam the queue (8.1 step 8)
                update_log.warning("bot update failed: %s", type(exc).__name__)
            self._save_offset(update.update_id)
        return len(updates)

    async def run(self, stop: asyncio.Event, *, timeout: int = 50) -> None:
        """Poll until `stop` is set. Client errors are logged by type and retried with backoff."""
        backoff = _BACKOFF_START_S
        while not stop.is_set():
            try:
                await self.poll_once(timeout)
                backoff = _BACKOFF_START_S
            except Exception as exc:
                log.warning("bot poll failed: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop.wait(), backoff)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2, _BACKOFF_MAX_S)
