"""The only module that talks to Telegram (issue B1, tech-design 1, 2 and 8.1).

It wraps python-telegram-bot so the rest of the app sees a small `TelegramClient` protocol and
plain `Update` values. Tests pass a fake client; CI never reaches api.telegram.org (H7).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import telegram
from telegram.request import HTTPXRequest

# httpx logs each request URL at INFO, and a Bot API URL holds the bot token
# (api.telegram.org/bot<token>/...). Keep that logger at WARNING so the token never reaches a log.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Only these update kinds are fetched (tech-design 8.1); channel posts, edits and the rest are
# never delivered to us, so they can't reach the poller.
ALLOWED_UPDATES = ("message", "callback_query")


@dataclass(frozen=True)
class Update:
    update_id: int
    user_id: int | None
    chat_id: int | None
    chat_type: str | None
    text: str | None
    sent_at: datetime | None
    voice: bool = False
    photo: bool = False
    callback_id: str | None = None
    callback_data: str | None = None


class TelegramClient(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> list[Update]: ...

    async def send_message(self, chat_id: int, text: str) -> None: ...

    async def answer_callback(self, callback_id: str) -> None: ...

    # B3 (tech-design 8.4): one row of inline buttons, each (label, callback_data); returns
    # Telegram's message id. Plain text, no parse mode.
    async def send_buttons(
        self, chat_id: int, text: str, buttons: Sequence[tuple[str, str]]
    ) -> int: ...

    # B3: replace a message's text and drop its buttons.
    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None: ...


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def from_ptb(update: telegram.Update) -> Update:
    """Convert a python-telegram-bot update into our plain `Update`."""
    query = update.callback_query
    if query is not None:
        message = query.message
        chat = message.chat if message is not None else None
        return Update(
            update_id=update.update_id,
            user_id=query.from_user.id,
            chat_id=chat.id if chat is not None else None,
            chat_type=chat.type if chat is not None else None,
            text=None,
            sent_at=_utc(message.date) if message is not None else None,
            callback_id=query.id,
            callback_data=query.data,
        )
    message = update.message
    if message is None:
        return Update(update.update_id, None, None, None, None, None)
    user = message.from_user
    return Update(
        update_id=update.update_id,
        user_id=user.id if user is not None else None,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        text=message.text,
        sent_at=_utc(message.date),
        voice=message.voice is not None or message.audio is not None,
        photo=bool(message.photo) or message.document is not None,
    )


class PTBClient:
    """The real client. `token` is the bot token from Fly secrets; never logged."""

    def __init__(self, token: str, *, long_poll_timeout: int = 50) -> None:
        # The long poll holds the read open for up to `timeout` seconds, so its read timeout
        # must be longer than that.
        self._bot = telegram.Bot(
            token,
            get_updates_request=HTTPXRequest(read_timeout=long_poll_timeout + 15),
        )
        self._ready = False

    async def _init(self) -> None:
        if not self._ready:
            await self._bot.initialize()
            self._ready = True

    async def get_updates(self, offset: int | None, timeout: int) -> list[Update]:
        await self._init()
        updates = await self._bot.get_updates(
            offset=offset, timeout=timeout, allowed_updates=list(ALLOWED_UPDATES)
        )
        return [from_ptb(u) for u in updates]

    async def send_message(self, chat_id: int, text: str) -> None:
        await self._init()
        await self._bot.send_message(chat_id=chat_id, text=text)

    async def answer_callback(self, callback_id: str) -> None:
        await self._init()
        await self._bot.answer_callback_query(callback_id)

    async def send_buttons(
        self, chat_id: int, text: str, buttons: Sequence[tuple[str, str]]
    ) -> int:
        await self._init()
        markup = telegram.InlineKeyboardMarkup(
            [[telegram.InlineKeyboardButton(label, callback_data=data) for label, data in buttons]]
        )
        message = await self._bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        return int(message.message_id)

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        await self._init()
        # No reply_markup: Telegram drops the inline keyboard.
        await self._bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id)

    async def aclose(self) -> None:
        if self._ready:
            await self._bot.shutdown()
            self._ready = False
