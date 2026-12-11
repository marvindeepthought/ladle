"""Shared harness for the I3 acceptance tests (I4 and G2): bill photos through the bot.

Loaded by `acceptance/test_i4_bill_photo.py` and `acceptance/test_g2_bill_injection.py` with
importlib (like `fixtures/k2/world.py`); it is not a test module. It imports `app` only inside
`make_env`, after the temp database path is set.

Everything here is synthetic: invented stores, items and Telegram IDs; the two PNG bills in
this folder were drawn for these tests (listed in `acceptance/fixtures/SYNTHETIC`). Every model
and Telegram call goes to a fake below; nothing touches the network (the H7 plugin would fail
the run).
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import inspect
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
BILL_VALID_PNG = HERE / "bill_valid.png"
BILL_INJECTION_PNG = HERE / "bill_injection.png"
DB_ENV = "LADLE_DB_PATH"

# Synthetic allow-list (invented small IDs; never real ones).
K_USER, K_CHAT = 4301, 5301
W_USER, W_CHAT = 4302, 5402
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)
CHAT_OF = {"k": K_CHAT, "w": W_CHAT}
USER_OF = {"k": K_USER, "w": W_USER}

T0 = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)  # Sun 13 Dec 2026, 10:00 IST

# Synthetic catalog items: item, category, shelf_days, perishable, always_stocked.
ITEMS = [
    ("duskpea", "veg", 4, 1, 0),
    ("emberleaf", "veg", 3, 1, 0),
    ("ashgourd", "veg", 6, 1, 0),
    ("quillgrain", "staple", 180, 0, 1),
]
# Confirmed aliases, so the fixture lines normalize without a model call (tech-design 7.2).
ALIASES = [("DSKP LOOSE", "duskpea"), ("EMBRLF BUNCH", "emberleaf")]

STORE = "Lantern Lane Greens"
LINES = [
    {"raw_name": "DSKP LOOSE", "qty": 2, "unit": "kg", "price": 600.0, "category": "veg"},
    {"raw_name": "EMBRLF BUNCH", "qty": 4, "unit": "bunch", "price": 400.0, "category": "veg"},
    {"raw_name": "QUILLGRAIN 1KG", "qty": 1, "unit": "kg", "price": 234.5, "category": "staple"},
]
UNKNOWN_LINE = {"raw_name": "ZQ GRN PACK", "qty": 1, "unit": "pc", "price": 50.0, "category": "veg"}


def bill(**over: Any) -> dict[str, Any]:
    """An extraction answer in the 6.7 schema: the valid fixture bill, with overrides."""
    out: dict[str, Any] = {
        "is_bill": True,
        "store": STORE,
        "purchased_on": "2026-12-12",
        "order_ref": None,
        "total": 1234.5,
        "lines": [dict(line) for line in LINES],
    }
    out.update(over)
    return out


# Every raw name any fixture line uses, so the normalization fake can find them in a request.
KNOWN_RAW_NAMES = [line["raw_name"] for line in LINES] + [UNKNOWN_LINE["raw_name"]]

# B2's choose_action tool input: every field present, "" or 0 unless given (tech-design 8.2).
FIELDS = [
    "from_date",
    "to_date",
    "month",
    "group_by",
    "source",
    "date",
    "slot",
    "dish",
    "preference",
    "reason",
    "status",
    "actual_dish",
    "note_type",
    "item",
    "qty",
    "price",
    "note_id",
    "answer",
    "bill_id",
    "line",
    "field",
    "value",
    "question",
]
NUMERIC = {"qty", "price", "note_id", "bill_id", "line"}


def raw(action: str, **fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"action": action}
    for name in FIELDS:
        out[name] = 0 if name in NUMERIC else ""
    out.update(fields)
    return out


# --------------------------------------------------------------------------- request helpers


def get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def schema_of(request: dict[str, Any]) -> dict[str, Any] | None:
    config = request.get("output_config") or {}
    fmt = get(config, "format")
    if fmt is None:
        fmt = request.get("output_format")
    if fmt is None:
        return None
    schema = get(fmt, "schema")
    return schema if isinstance(schema, dict) else None


def system_text(request: dict[str, Any]) -> str:
    system = request.get("system")
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "".join(get(b, "text", "") or "" for b in system)
    return ""


def user_text(request: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in request.get("messages") or []:
        if get(msg, "role") != "user":
            continue
        content = get(msg, "content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                parts.append(get(block, "text", "") or "")
    return "\n".join(parts)


def is_extraction(request: dict[str, Any]) -> bool:
    schema = schema_of(request)
    return schema is not None and '"is_bill"' in json.dumps(schema)


def is_intent(request: dict[str, Any]) -> bool:
    return bool(request.get("tools"))


def _wrap(schema: dict[str, Any], answers: list[dict[str, Any]]) -> Any:
    if schema.get("type") == "array":
        return answers
    arrays = [k for k, v in (schema.get("properties") or {}).items() if v.get("type") == "array"]
    if schema.get("type") == "object" and len(arrays) == 1:
        return {arrays[0]: answers}
    pytest.fail("I4: the normalization output schema is not the 7.2 shape")


# --------------------------------------------------------------------------- fake model


def usage(inp: int = 900, out: int = 150) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def message(blocks: list[Any], stop_reason: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=blocks,
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=usage(),
    )


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def tool_use(payload: dict[str, Any], n: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        type="tool_use", id=f"toolu_fake_{n}", name="choose_action", input=payload
    )


def extraction_reply(payload: dict[str, Any]) -> SimpleNamespace:
    """What the model returns for a structured-output extraction: the JSON as one text block."""
    return message([text_block(json.dumps(payload))], "end_turn")


def intent_reply(payload: dict[str, Any]) -> SimpleNamespace:
    return message([tool_use(payload)], "tool_use")


@dataclass
class FakeMessages:
    """Fake SDK `messages` (tech-design 7.1). Requests are routed by shape:
    tools set -> bot intent; an output schema naming `is_bill` -> extraction; else normalization.
    """

    extraction: list[Any] = field(default_factory=list)
    intent: list[Any] = field(default_factory=list)
    suggest: dict[str, str | None] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if is_intent(request):
            queue = self.intent
            kind = "bot intent"
        elif is_extraction(request):
            queue = self.extraction
            kind = "extraction"
        else:
            return self._normalize(request)
        if not queue:
            raise AssertionError(f"I4 test: an unplanned {kind} model call")
        out = queue.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out

    def _normalize(self, request: dict[str, Any]) -> Any:
        schema = schema_of(request)
        if schema is None:
            raise AssertionError("I4 test: a model call that is neither intent, bill nor items")
        text = user_text(request)
        found = sorted(
            (text.find(json.dumps(n)), n) for n in KNOWN_RAW_NAMES if json.dumps(n) in text
        )
        names = [n for _pos, n in found]
        answers = [{"name_index": i, "item": self.suggest.get(n)} for i, n in enumerate(names)]
        return message([text_block(json.dumps(_wrap(schema, answers)))], "end_turn")

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        if kind == "extraction":
            return [r for r in self.created if is_extraction(r)]
        if kind == "intent":
            return [r for r in self.created if is_intent(r)]
        return [r for r in self.created if not is_extraction(r) and not is_intent(r)]


class FakeModel:
    def __init__(self) -> None:
        self.messages = FakeMessages()


class FakeAPIError(Exception):
    def __init__(self, status_code: int, message_text: str) -> None:
        super().__init__(message_text)
        self.status_code = status_code


# --------------------------------------------------------------------------- fake Telegram


class AwaitableBytes(bytes):
    """Bytes that can also be awaited, so the fake serves `download_file` whether the client
    method is called sync or async (8.1's other client methods are async)."""

    def __await__(self) -> Any:
        if False:  # pragma: no cover - makes this a generator
            yield None
        return bytes(self)


@dataclass
class FakeTelegram:
    telegram_mod: Any
    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    downloads: list[tuple[str, int]] = field(default_factory=list)
    next_message_id: int = 900

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        self.next_message_id += 1
        self.calls.append(
            ("send_buttons", (chat_id, text, [tuple(b) for b in buttons], self.next_message_id))
        )
        return self.next_message_id

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        self.calls.append(("edit_message", (chat_id, message_id, text)))

    def download_file(self, file_id: str, max_bytes: int) -> Any:
        self.downloads.append((file_id, max_bytes))
        data = self.files[file_id]
        if len(data) > max_bytes:
            too_big = getattr(self.telegram_mod, "FileTooBig", None)
            if too_big is None:
                pytest.fail("I4: app.bot.telegram has no FileTooBig (tech-design 6.7)")
            raise too_big(f"file is {len(data)} bytes")
        return AwaitableBytes(data)

    def mark(self) -> int:
        return len(self.calls)

    def outgoing_since(self, mark: int) -> list[tuple[str, Any]]:
        return [(n, a) for n, a in self.calls[mark:] if n != "answer_callback"]

    def since(self, mark: int, name: str) -> list[Any]:
        return [a for n, a in self.calls[mark:] if n == name]

    def all_texts(self) -> list[str]:
        out = []
        for name, args in self.calls:
            if name in ("send_message", "send_buttons", "edit_message"):
                out.append(args[1] if name != "edit_message" else args[2])
        return out


# --------------------------------------------------------------------------- environment

# Tables a bill photo, a tap or a correction may write (or that log runs and calls).
BOT_TABLES = {"events", "llm_calls", "runs", "bot_messages", "bot_offset", "proposals"}


@dataclass
class Env:
    db_path: Path
    media_dir: Path
    mods: dict[str, Any]

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def snapshot(self, exempt: set[str]) -> dict[str, list[tuple[Any, ...]]]:
        out: dict[str, list[tuple[Any, ...]]] = {}
        with sqlite3.connect(self.db_path) as conn:
            names = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for name in names:
                if name in exempt:
                    continue
                cur = conn.execute(f'SELECT * FROM "{name}"')  # noqa: S608 (names from schema)
                out[name] = sorted(cur.fetchall(), key=repr)
        return out

    def events(self, etype: str | None = None) -> list[dict[str, Any]]:
        out = []
        for item in self.rows("SELECT * FROM events ORDER BY rowid"):
            if etype is not None and item["type"] != etype:
                continue
            payload = item["payload"]
            item["payload"] = json.loads(payload) if isinstance(payload, str) else payload
            out.append(item)
        return out

    def purchases(self) -> list[dict[str, Any]]:
        return self.rows("SELECT * FROM purchases ORDER BY id")

    def lines(self, purchase_id: int) -> list[dict[str, Any]]:
        return self.rows(
            "SELECT * FROM purchase_lines WHERE purchase_id = ? ORDER BY id", (purchase_id,)
        )

    def pantry(self) -> list[dict[str, Any]]:
        return self.rows("SELECT * FROM pantry_items ORDER BY id")

    def in_stock(self) -> dict[str, dict[str, Any]]:
        rows = [r for r in self.pantry() if r["status"] == "in_stock"]
        out = {r["item"]: r for r in rows}
        assert len(out) == len(rows), f"more than one in_stock row for an item: {rows}"
        return out

    def alias(self, raw_name: str) -> dict[str, Any] | None:
        rows = self.rows(
            "SELECT * FROM item_aliases WHERE raw_name = ? AND deleted = 0", (raw_name,)
        )
        return rows[0] if rows else None

    def spend_by_store(self, month: str = "2026-12") -> dict[str, float]:
        spend = importlib.import_module("app.spend")
        with sqlite3.connect(self.db_path) as conn:
            return dict(spend.spend_totals(conn, month, "store"))

    def llm_purposes(self) -> list[str]:
        return [r["purpose"] for r in self.rows("SELECT purpose FROM llm_calls ORDER BY id")]


def make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str) -> Env:
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "BOT_USERS",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "LADLE_MEDIA_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    media_dir = tmp_path / "media"
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        main = importlib.import_module("app.main")
        from fastapi.testclient import TestClient

        with TestClient(main.app):
            pass  # startup applies every migration
    except ImportError as exc:
        pytest.fail(f"{tag}: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO items (item, category, shelf_days, perishable, always_stocked) "
            "VALUES (?, ?, ?, ?, ?)",
            ITEMS,
        )
        conn.executemany(
            "INSERT INTO item_aliases (raw_name, item, confirmed_at, deleted) VALUES (?, ?, ?, 0)",
            [(r, i, "2026-12-01T05:00:00+00:00") for r, i in ALIASES],
        )
    mods: dict[str, Any] = {}
    for key, name in (
        ("telegram", "app.bot.telegram"),
        ("poller", "app.bot.poller"),
        ("intent", "app.bot.intent"),
        ("proposals", "app.bot.proposals"),
        ("llm", "app.llm"),
        ("clock", "app.clock"),
    ):
        mods[key] = importlib.import_module(name)
    for key, name in (("bills", "app.bot.bills"), ("extract", "app.extract")):
        try:
            mods[key] = importlib.import_module(name)
        except ImportError as exc:
            pytest.fail(f"{tag}: {name} does not exist yet (tech-design 6.7): {exc!r}")
    return Env(db_path, media_dir, mods)


@dataclass
class Bot:
    env: Env
    model: FakeModel
    telegram: FakeTelegram
    llm: Any
    poller: Any
    proposals: Any
    bills: Any
    tag: str
    next_update: int = 300

    def _run(self, update: Any, at: datetime) -> None:
        self.telegram.batches.append([update])

        async def go() -> None:
            fetched = await self.poller.poll_once(timeout=0)
            assert fetched == 1
            drained = self.bills.drain()
            if inspect.isawaitable(drained):
                await drained

        with self.env.mods["clock"].frozen(at):
            asyncio.run(go())

    def photo(
        self,
        data: bytes,
        *,
        role: str = "k",
        at: datetime = T0,
        file_size: int | None | str = "len",
        mime_type: str = "image/png",
    ) -> str:
        """One photo sent to the bot (a PNG sent as a document, so `mime_type` is image/png)."""
        file_id = f"fake-file-{self.next_update}"
        self.telegram.files[file_id] = data
        size = len(data) if file_size == "len" else file_size
        try:
            update = self.env.mods["telegram"].Update(
                update_id=self.next_update,
                user_id=USER_OF[role],
                chat_id=CHAT_OF[role],
                chat_type="private",
                text=None,
                sent_at=at,
                photo=True,
                file_id=file_id,
                file_size=size,
                mime_type=mime_type,
            )
        except TypeError as exc:
            pytest.fail(
                f"{self.tag}: Update has no file_id / file_size / mime_type yet "
                f"(tech-design 6.7, 8.1 additions): {exc!r}"
            )
        self.next_update += 1
        self._run(update, at)
        return file_id

    def say(self, payload: dict[str, Any], *, role: str = "k", at: datetime = T0) -> None:
        """One text message; the fake model answers with this choose_action input."""
        self.model.messages.intent.append(intent_reply(payload))
        update = self.env.mods["telegram"].Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role],
            chat_type="private",
            text="please fix that bill line",
            sent_at=at,
        )
        self.next_update += 1
        self._run(update, at)

    def tap(self, data: str, *, role: str = "k", at: datetime = T0 + timedelta(minutes=2)) -> None:
        update = self.env.mods["telegram"].Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role],
            chat_type="private",
            text=None,
            sent_at=at,
            callback_id=f"cbq-i4-{self.next_update}",
            callback_data=data,
        )
        self.next_update += 1
        self._run(update, at)

    def last_buttons(self, since: int = 0) -> tuple[int, str, list[tuple[str, str]], int]:
        sent = self.telegram.since(since, "send_buttons")
        assert sent, f"{self.tag}: no message with buttons (send_buttons) was sent"
        chat, text, buttons, mid = sent[-1]
        return chat, text, buttons, mid

    def last_pid(self, since: int = 0) -> str:
        _c, _t, buttons, _m = self.last_buttons(since)
        assert buttons and buttons[0][1].startswith("c:"), f"not a proposal: {buttons}"
        return buttons[0][1][2:]


def make_bot(env: Env, tag: str, *, with_model: bool = True, month_cap_usd: float = 14.0) -> Bot:
    mods = env.mods
    model = FakeModel()
    llm = mods["llm"].LLM(env.db_path, model, month_cap_usd=month_cap_usd) if with_model else None
    telegram = FakeTelegram(mods["telegram"])
    users = mods["poller"].load_users(BOT_USERS_RAW)
    proposals = mods["proposals"].Proposals(env.db_path, telegram, users)
    bills = mods["bills"].Bills(env.db_path, llm, telegram, users, media_dir=env.media_dir)
    proposals.register(bills.correction_spec())
    intent = mods["intent"].Intent(env.db_path, llm, telegram, handlers=proposals.handlers())

    async def on_callback(user: Any, data: str) -> None:
        # As tech-design 6.7 wires it in app.main: `b:` to the bills, the rest to proposals.
        target = bills.on_callback if data.startswith("b:") else proposals.on_callback
        result = target(user, data)
        if inspect.isawaitable(result):
            await result

    try:
        poller = mods["poller"].Poller(
            env.db_path,
            telegram,
            users,
            on_text=intent.on_text,
            on_callback=on_callback,
            on_photo=bills.on_photo,
        )
    except TypeError as exc:
        pytest.fail(f"{tag}: Poller takes no on_photo yet (tech-design 6.7): {exc!r}")
    return Bot(env, model, telegram, llm, poller, proposals, bills, tag)


def b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")
