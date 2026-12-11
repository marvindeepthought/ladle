"""Unit tests for I3 (tech-design 6.7): Telegram photo fields, extraction parsing, the pantry
fan-out per line, the callback router and the corners the acceptance tests leave open.
Every model and Telegram call is faked; data is synthetic."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import telegram as ptb

from app import db, extract, intake
from app.bot import bills as bot_bills
from app.bot import proposals as bot_proposals
from app.bot import telegram as bot_telegram
from app.bot.poller import TEXT_ONLY_REPLY, Poller, load_users
from app.bot.telegram import FileTooBig, PTBClient, Update, from_ptb

USERS = json.dumps([{"user_id": 7, "chat_id": 7, "role": "k", "admin": True, "told_cook": False}])


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def _update(data: dict[str, Any]) -> ptb.Update:
    upd = ptb.Update.de_json(data, None)
    assert upd is not None
    return upd


def _msg(**extra: Any) -> dict[str, Any]:
    chat = {"id": 7, "type": "private"}
    user = {"id": 7, "is_bot": False, "first_name": "x"}
    return {"message_id": 5, "date": 1_800_000_000, "chat": chat, "from": user, **extra}


def _size(fid: str, w: int, h: int) -> dict[str, Any]:
    return {"file_id": fid, "file_unique_id": fid + "u", "width": w, "height": h, "file_size": w}


# --------------------------------------------------------------------------- Telegram


def test_from_ptb_picks_the_largest_photo_size_within_the_model_edge() -> None:
    sizes = [
        _size("s", 90, 67),
        _size("m", 1280, 960),
        _size("l", 2560, 1920),
        _size("x", 4000, 3000),
    ]
    got = from_ptb(_update({"update_id": 1, "message": _msg(photo=sizes)}))
    assert got.photo and got.text is None
    assert (got.file_id, got.file_size, got.mime_type) == ("l", 2560, "image/jpeg")


def test_from_ptb_takes_the_smallest_size_when_none_fits() -> None:
    sizes = [_size("x", 4000, 3000), _size("y", 3000, 2600)]
    got = from_ptb(_update({"update_id": 1, "message": _msg(photo=sizes)}))
    assert got.file_id == "y"


@pytest.mark.parametrize(
    ("mime", "is_photo"), [("image/png", True), ("IMAGE/WEBP", True), ("application/pdf", False)]
)
def test_from_ptb_image_documents_only(mime: str, is_photo: bool) -> None:
    doc = {"file_id": "d", "file_unique_id": "du", "mime_type": mime, "file_size": 10}
    got = from_ptb(_update({"update_id": 1, "message": _msg(document=doc)}))
    assert got.photo is is_photo
    assert got.file_id == ("d" if is_photo else None)
    if is_photo:
        assert got.mime_type == mime.lower()


class _File:
    def __init__(self, data: bytes, size: int | None) -> None:
        self.data, self.file_size = data, size

    async def download_as_bytearray(self) -> bytearray:
        return bytearray(self.data)


class _Bot:
    def __init__(self, file: _File) -> None:
        self.file = file

    async def initialize(self) -> None:
        pass

    async def get_file(self, file_id: str) -> _File:
        return self.file


@pytest.mark.parametrize(
    ("data", "size", "ok"),
    [(b"abc", 3, True), (b"abc", 99, False), (b"abcdef", None, False), (b"ab", None, True)],
)
def test_ptb_download_file_checks_the_reported_size_and_the_bytes(
    data: bytes, size: int | None, ok: bool
) -> None:
    client = PTBClient("1:" + "a" * 10)
    client._bot = _Bot(_File(data, size))  # type: ignore[assignment]

    async def go() -> bytes:
        return await client.download_file("f", 4)

    if ok:
        assert asyncio.run(go()) == data
    else:
        with pytest.raises(FileTooBig):
            asyncio.run(go())


class _Fake:
    def __init__(self) -> None:
        self.batches: list[list[Update]] = []
        self.sent: list[str] = []

    async def get_updates(self, offset: int | None, timeout: int) -> list[Update]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append(text)

    async def answer_callback(self, callback_id: str) -> None:
        pass

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        self.sent.append(text)
        return 1

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        pass

    async def download_file(self, file_id: str, max_bytes: int) -> bytes:
        return b""


def test_poller_without_on_photo_keeps_the_text_only_reply(db_path: Path) -> None:
    fake = _Fake()
    photo = Update(1, 7, 7, "private", None, None, photo=True, file_id="f", mime_type="image/jpeg")
    fake.batches.append([photo])
    asyncio.run(Poller(db_path, fake, load_users(USERS)).poll_once(timeout=0))
    assert fake.sent == [TEXT_ONLY_REPLY]


# --------------------------------------------------------------------------- extraction


def _reply(payload: Any, stop: str = "end_turn") -> SimpleNamespace:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def test_parse_cleans_and_checks_every_value() -> None:
    line = {"raw_name": " \x1bA\tB ", "qty": True, "unit": "", "price": 1e400, "category": None}
    payload = {
        "is_bill": True,
        "store": "s" * 100,
        "purchased_on": 12,
        "order_ref": "  ",
        "total": "10",
        "lines": [
            line,
            "junk",
            {"raw_name": "", "qty": 2, "unit": "kg", "price": 5, "category": 3},
        ],
    }
    read = extract.parse(_reply(payload))
    assert read.kind == "bill" and read.extraction is not None
    ex = read.extraction
    assert ex.store == "s" * 80
    assert (ex.purchased_on, ex.order_ref, ex.total) == (None, None, None)
    assert ex.lines[0] == intake.Line(raw_name="A B", qty=None, unit=None, price=None)
    assert ex.lines[1] == intake.Line(raw_name="unreadable", qty=2.0, unit="kg", price=5.0)


def test_parse_keeps_at_most_max_lines() -> None:
    lines = [{"raw_name": "n", "qty": 1, "unit": None, "price": 1, "category": None}] * 150
    read = extract.parse(
        _reply(
            {
                "is_bill": True,
                "store": None,
                "purchased_on": None,
                "order_ref": None,
                "total": 1,
                "lines": lines,
            }
        )
    )
    assert read.extraction is not None and len(read.extraction.lines) == extract.MAX_LINES


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (_reply([]), "unreadable"),
        (_reply({"is_bill": True}), "unreadable"),
        (_reply({"is_bill": "yes", "lines": []}), "not_bill"),
        (_reply({"is_bill": True, "lines": ["x"]}), "not_bill"),
    ],
)
def test_parse_odd_answers(reply: Any, kind: str) -> None:
    assert extract.parse(reply).kind == kind


def test_extraction_schema_stays_inside_the_union_limit() -> None:
    dumped = json.dumps(extract.OUTPUT_FORMAT)
    assert dumped.count('"anyOf"') == 8  # strict-schema limit is 16 (b2 notes, tech-design 6.7)


# --------------------------------------------------------------------------- fan-out per line


def test_fan_out_line_writes_once_and_only_for_tracked_items(db_path: Path) -> None:
    conn = db.connect(db_path)
    conn.executemany(
        "INSERT INTO items (item, shelf_days, always_stocked) VALUES (?, ?, ?)",
        [("leafy", 2, 0), ("grain", None, 1)],
    )
    pid = intake.new_purchase(conn, source="photo")
    intake.save_extraction(
        conn,
        pid,
        intake.Extraction(
            "S",
            "2026-12-01",
            None,
            2.0,
            [
                intake.Line("a", 1, "kg", 1.0, item="leafy"),
                intake.Line("b", 1, "kg", 1.0, item="grain"),
            ],
        ),
    )
    a, b = (r[0] for r in conn.execute("SELECT id FROM purchase_lines ORDER BY id"))
    assert intake.fan_out_line(conn, a) is True
    assert intake.fan_out_line(conn, a) is False  # already in stock
    assert intake.fan_out_line(conn, b) is False  # a staple
    rows = conn.execute("SELECT item, bought_on, expires_on FROM pantry_items").fetchall()
    assert rows == [("leafy", "2026-12-01", "2026-12-03")]


# --------------------------------------------------------------------------- the rest


def test_none_kind_has_no_touched_row(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    assert bot_proposals.touched(conn, "none", {}) == (None, None)


def test_callbacks_that_are_not_bill_buttons_are_ignored(db_path: Path) -> None:
    fake = _Fake()
    users = load_users(USERS)
    bills = bot_bills.Bills(db_path, None, fake, users, media_dir=db_path.parent / "m")
    user = next(iter(users.values()))
    for data in (None, "b:ok", "b:zz:1", "b:ok:x", "c:abc", "b:ls:" + "9" * 30):
        asyncio.run(bills.on_callback(user, data))
    asyncio.run(bills.on_callback(user, "b:ls:404"))  # unknown bill: nothing to show
    assert fake.sent == []


def test_show_lines_is_split_for_long_bills(db_path: Path) -> None:
    conn = db.connect(db_path)
    pid = intake.new_purchase(conn, source="photo")
    lines = [intake.Line("n" * 40, None, None, 1.0) for _ in range(150)]
    intake.save_extraction(conn, pid, intake.Extraction(None, None, None, 150.0, lines))
    fake = _Fake()
    users = load_users(USERS)
    bills = bot_bills.Bills(db_path, None, fake, users, media_dir=db_path.parent / "m")
    asyncio.run(bills.on_callback(next(iter(users.values())), f"b:ls:{pid}"))
    assert len(fake.sent) >= 2 and all(len(t) <= 4000 for t in fake.sent)
    assert "\n".join(fake.sent).count("→ no item, ₹1.00") == 150


def test_main_router_sends_bill_buttons_to_bills(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from app import main
    from app.bot import poller as bot_poller

    seen: dict[str, Any] = {}

    class Recorder(bot_poller.Poller):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.update(kwargs)
            super().__init__(*args, **kwargs)

        async def run(self, stop: asyncio.Event, *, timeout: int = 50) -> None:
            await stop.wait()

    calls: list[tuple[str, str | None]] = []

    async def bills_cb(self: Any, user: Any, data: str | None) -> None:
        calls.append(("bills", data))

    async def proposals_cb(self: Any, user: Any, data: str | None) -> None:
        calls.append(("proposals", data))

    monkeypatch.setenv("LADLE_DB_PATH", str(db_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:" + "a" * 10)
    monkeypatch.setenv("BOT_USERS", USERS)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(main.bot_poller, "Poller", Recorder)
    monkeypatch.setattr(main.bot_telegram, "PTBClient", lambda token: _Closing())
    monkeypatch.setattr(bot_bills.Bills, "on_callback", bills_cb)
    monkeypatch.setattr(bot_proposals.Proposals, "on_callback", proposals_cb)
    with TestClient(main.app):
        router = seen["on_callback"]
        user = next(iter(load_users(USERS).values()))

        async def go() -> None:
            await router(user, "b:ok:1")
            await router(user, "c:abc")
            await router(user, None)

        asyncio.run(go())
    assert calls == [("bills", "b:ok:1"), ("proposals", "c:abc"), ("proposals", None)]


class _Closing(_Fake):
    async def aclose(self) -> None:
        pass


def test_telegram_module_exports() -> None:
    assert bot_telegram.MAX_EDGE_PX == 2576
    assert bot_telegram.IMAGE_TYPES == {"image/jpeg", "image/png", "image/webp"}


class _Model:
    """Fake SDK client: one scripted extraction reply."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.messages = self

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=10)

    def create(self, **request: Any) -> Any:
        return self.reply


def _photo(users: Any) -> Any:
    from app.bot.poller import PhotoIncoming

    return PhotoIncoming(1, 1, next(iter(users.values())), "f", 3, "image/png", None)


def test_a_photo_that_is_not_a_bill_is_not_kept(db_path: Path) -> None:
    from app.llm import LLM

    reply = _reply(
        {
            "is_bill": False,
            "store": None,
            "purchased_on": None,
            "order_ref": None,
            "total": None,
            "lines": [],
        }
    )
    reply.usage = SimpleNamespace(
        input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    fake = _Fake()

    async def download(file_id: str, max_bytes: int) -> bytes:
        return b"png"

    fake.download_file = download  # type: ignore[method-assign]
    users = load_users(USERS)
    media = db_path.parent / "m"
    bills = bot_bills.Bills(db_path, LLM(db_path, _Model(reply)), fake, users, media_dir=media)
    asyncio.run(bills.process(_photo(users)))
    assert fake.sent == [bot_bills.NOT_A_BILL]
    assert list((media / "bills").iterdir()) == []
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT deleted, raw_path FROM purchases").fetchall() == [(1, None)]


def test_any_other_failure_after_reading_gets_a_reply(db_path: Path) -> None:
    fake = _Fake()

    async def broken(file_id: str, max_bytes: int) -> bytes:
        raise ConnectionError("down")

    fake.download_file = broken  # type: ignore[method-assign]
    users = load_users(USERS)
    bills = bot_bills.Bills(db_path, object(), fake, users, media_dir=db_path.parent / "m")  # type: ignore[arg-type]

    async def go() -> None:
        await bills.on_photo(_photo(users))
        await bills.drain()

    asyncio.run(go())
    assert fake.sent == [bot_bills.READING, bot_bills.BILL_FAILED]
