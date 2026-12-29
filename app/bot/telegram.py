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
import telegram.error
from telegram.request import HTTPXRequest

from app import clock

log = logging.getLogger(__name__)

# httpx logs each request URL at INFO, and a Bot API URL holds the bot token
# (api.telegram.org/bot<token>/...). Keep that logger at WARNING so the token never reaches a log.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Only these update kinds are fetched (tech-design 8.1); channel posts, edits and the rest are
# never delivered to us, so they can't reach the poller.
ALLOWED_UPDATES = ("message", "callback_query")

# Bill photos (I3, tech-design 6.7). The model reads these image types (Anthropic vision docs,
# read 11 Dec 2026); a document of any other type is not a photo.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
# Sonnet 5.5's own high-resolution limit (same docs): a bigger image is downscaled by the API,
# so the largest Telegram size up to this edge is picked and nothing is resized here.
MAX_EDGE_PX = 2576


class FileTooBig(Exception):
    """A file is larger than the caller's limit (by Telegram's reported size or bytes read)."""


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
    # I3 (tech-design 6.7): the photo or image document to download, when `photo` is True.
    file_id: str | None = None
    file_size: int | None = None
    mime_type: str | None = None


class TelegramClient(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> list[Update]: ...

    async def send_message(self, chat_id: int, text: str) -> None: ...

    async def answer_callback(self, callback_id: str) -> None: ...

    # B3 (tech-design 8.4): one row of inline buttons, each (label, callback_data); returns
    # Telegram's message id. Plain text, no parse mode.
    async def send_buttons(
        self, chat_id: int, text: str, buttons: Sequence[tuple[str, str]]
    ) -> int: ...

    # M4 (tech-design 11.7): one URL button per row, each (label, url). A message Telegram
    # refuses is sent again without its buttons.
    async def send_links(
        self, chat_id: int, text: str, links: Sequence[tuple[str, str]]
    ) -> None: ...

    # B3: replace a message's text and drop its buttons.
    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None: ...

    # I3 (tech-design 6.7): the file's bytes; raises FileTooBig above `max_bytes`.
    async def download_file(self, file_id: str, max_bytes: int) -> bytes: ...


def _utc(value: datetime | None) -> datetime | None:
    """Telegram's send time in UTC, on the app's clock: in a dry run Telegram stamps the
    real time, so the dry-run offset is added (tech-design 6.11); 0 everywhere else."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC) + clock.dry_run_offset()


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
    file_id, file_size, mime_type = _image(message)
    return Update(
        update_id=update.update_id,
        user_id=user.id if user is not None else None,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        text=message.text,
        sent_at=_utc(message.date),
        voice=message.voice is not None or message.audio is not None,
        photo=file_id is not None,
        file_id=file_id,
        file_size=file_size,
        mime_type=mime_type,
    )


def pick_size(sizes: Sequence[telegram.PhotoSize]) -> telegram.PhotoSize:
    """The largest size whose long edge is at most MAX_EDGE_PX, else the smallest."""
    by_area = sorted(sizes, key=lambda s: s.width * s.height)
    fitting = [s for s in by_area if max(s.width, s.height) <= MAX_EDGE_PX]
    return fitting[-1] if fitting else by_area[0]


def _image(message: telegram.Message) -> tuple[str | None, int | None, str | None]:
    """(file_id, file_size, mime_type) of a photo or an image document, else Nones."""
    if message.photo:
        size = pick_size(message.photo)
        return size.file_id, size.file_size, "image/jpeg"
    doc = message.document
    if doc is not None and (doc.mime_type or "").lower() in IMAGE_TYPES:
        return doc.file_id, doc.file_size, (doc.mime_type or "").lower()
    return None, None, None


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
        # M5 (tech-design 11.8): chat id -> the label of the one key that stays under that chat.
        self.under_chat: dict[int, str] = {}

    async def _send_plain(self, chat_id: int, text: str) -> None:
        """Plain text; it brings the chat's key with it, as Telegram shows one only that way."""
        label = self.under_chat.get(chat_id)
        markup = (
            None
            if label is None
            else telegram.ReplyKeyboardMarkup([[label]], resize_keyboard=True, is_persistent=True)
        )
        await self._bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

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
        await self._send_plain(chat_id, text)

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

    async def send_links(self, chat_id: int, text: str, links: Sequence[tuple[str, str]]) -> None:
        await self._init()
        markup = telegram.InlineKeyboardMarkup(
            [[telegram.InlineKeyboardButton(label, url=url)] for label, url in links]
        )
        try:
            await self._bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except telegram.error.BadRequest as exc:
            # Refused, so nothing was sent: a bad link must not cost him the message.
            log.warning("links refused, sending the text alone: %s", type(exc).__name__)
            await self._send_plain(chat_id, text)

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        await self._init()
        # No reply_markup: Telegram drops the inline keyboard.
        await self._bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id)

    async def download_file(self, file_id: str, max_bytes: int) -> bytes:
        await self._init()
        file = await self._bot.get_file(file_id)
        if file.file_size is not None and file.file_size > max_bytes:
            raise FileTooBig("file is over the limit")
        data = bytes(await file.download_as_bytearray())
        if len(data) > max_bytes:
            raise FileTooBig("file is over the limit")
        return data

    async def aclose(self) -> None:
        if self._ready:
            await self._bot.shutdown()
            self._ready = False
