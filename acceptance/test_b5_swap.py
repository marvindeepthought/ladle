"""B5 Swap flow, named and preference (GitHub issue #34, specs/issues.md B5).

Criteria (prd 12, tech-design 16.4):
    B3   a swap to a dish that breaks a hard rule -> no proposal for it; the reply names the rule
         and offers <= 3 dishes that pass all rules.
    W5   a confirmed swap_meal proposal -> /kitchen/week.json shows the new dish; meal_swapped
         stored with via = bot.
    B2   (extended to swap_meal) a mocked model result produces a proposal and no change;
         Confirm applies it once (a second tap does nothing); Cancel, a tap after expires_at, and
         a tap from the other user or another chat don't. Covers the named dish and the
         preference path (prd 5.7: a second model call picks up to 3, offered as buttons).

Interface contract: specs/tech-design.md 8.6 (with 8.4 for proposals, 8.2 for `Intent`, 8.1 for
the poller and the Telegram client, 8.3 for week.json, 6.3/6.5 for the rules, 4 for the tables,
6.1 for the clock, prd 8.1 for the events). Names used: `app.bot.swap.Swaps` (`handler`,
`on_callback`), `app.swap.SPEC` (only to register it when `Proposals` has not), plus
`app.bot.proposals.Proposals` / `LIFETIME`, `app.bot.intent.Intent`, `app.llm.LLM`,
`app.bot.poller.Poller` / `load_users`, `app.bot.telegram.Update`, `app.clock.frozen`, and the
`proposals`, `meals`, `plans`, `dishes`, `items`, `pantry_items`, `notes` and `events` tables.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Wiring as `app.main` would do it: `Intent(handlers={**proposals.handlers(), "swap_meal":
  swaps.handler})`; the poller's callback goes to `swaps.on_callback` for `s:`/`m:` data and to
  `proposals.on_callback` otherwise (8.6 Buttons: routed before B3's `c:`/`x:`). If
  `proposals.handlers()` has no `swap_meal` after `Swaps(...)` is built, the test registers
  `app.swap.SPEC` with `proposals.register` (8.4 names `register`; 8.6 doesn't say who calls it).
- If `app.bot.swap` does not exist yet, the bot is built without it, so each test fails on its
  own assertion (no proposal, no options, no swap) instead of at import.
- Dates follow the real IST date, because `week.json` reads the server's real clock inside the
  TestClient thread (the frozen clock is a contextvar and does not reach it, 6.1). The bot side
  runs frozen at 10:00 IST on that date. D is the first cook day after today.
- The world for slot (D, lunch): current main Quillberry Kootu with side Dorai Poriyal (veg);
  D dinner Hollow Pongal. Mains that pass for D lunch: Marrow Rice, Fennel Upma, Tamarind Rasam,
  Cloudleaf Kuzhambu, Ravo Cakes (needs a chutney side: Pelu Chutney). Mains that fail: Bramble
  Curry (rule 2, no bramblebean in stock), Hollow Pongal (rule 3, same day as D dinner), Ember
  Dosa (rule 5, dinner only), Sunroot Fry (rule 6, an open exclude_item note). No perishable is
  urgent (cloudleaf expires after the next shop), and no passing main was ever planned, so the
  planner score ties and "top 3 by score" is the three lowest ids among the passing mains.
- "No change" is checked as: every table other than `events`, `llm_calls`, `runs`,
  `bot_messages`, `bot_offset` and `proposals` is the same before and after, and no event other
  than `bot_message` / `bot_proposal` was written.

Every model and Telegram call goes to a fake; no network (the H7 plugin would fail the run).
Dish and item names are synthetic; Telegram IDs are small invented numbers.
"""

from __future__ import annotations

import asyncio
import html
import importlib
import inspect
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
REPO_ROOT = Path(__file__).resolve().parent.parent
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
CATALOG = Path(__file__).resolve().parent / "fixtures" / "b5" / "catalog.json"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (invented small IDs; never real ones).
K_USER, K_CHAT = 4501, 5501
W_USER, W_CHAT = 4502, 5602
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)
CHAT_OF = {"k": K_CHAT, "w": W_CHAT}
USER_OF = {"k": K_USER, "w": W_USER}


def _first_cook_day_after(d: date) -> date:
    n = d + timedelta(days=1)
    while n.weekday() == 6:
        n += timedelta(days=1)
    return n


TODAY = datetime.now(IST).date()
T0 = datetime(TODAY.year, TODAY.month, TODAY.day, 10, 0, tzinfo=IST).astimezone(UTC)
D = _first_cook_day_after(TODAY)  # within today .. today + 7, never a Sunday
D_ISO = D.isoformat()


def long_day(d: date) -> str:
    """tech-design 8.4 long_day: `Friday 18 Dec`."""
    return f"{d.strftime('%A')} {d.day} {d.strftime('%b')}"


LONG_D = long_day(D)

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

UNCHANGED_EXEMPT = {"events", "llm_calls", "runs", "bot_messages", "bot_offset", "proposals"}
CHANGE_EVENTS = {"day_skipped", "meal_status_set", "meal_swapped", "note_added", "bot_push"}

PASSING_MAINS = [
    "Marrow Rice",
    "Fennel Upma",
    "Tamarind Rasam",
    "Cloudleaf Kuzhambu",
    "Ravo Cakes",
]
OFFER_DATA = re.compile(r"^s:(\d{8})([ld]):(\d+):([1-3])$")


def raw(action: str, **fields: Any) -> dict[str, Any]:
    """A tool input as the strict schema shapes it: every field present, "" or 0 unless given."""
    out: dict[str, Any] = {"action": action}
    for name in FIELDS:
        out[name] = 0 if name in NUMERIC else ""
    out.update(fields)
    return out


def swap(dish: str = "", preference: str = "", slot: str = "lunch") -> dict[str, Any]:
    return raw("swap_meal", date=D_ISO, slot=slot, dish=dish, preference=preference)


def as_td(value: Any) -> timedelta:
    return value if isinstance(value, timedelta) else timedelta(seconds=float(value))


# --------------------------------------------------------------------------- fake model


def usage() -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=900,
        output_tokens=150,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def tool_use(payload: dict[str, Any], n: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        type="tool_use", id=f"toolu_fake_{n}", name="choose_action", input=payload
    )


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def reply(blocks: list[Any], stop_reason: str = "tool_use") -> SimpleNamespace:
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


def preference_reply(dish_ids: list[int] | None = None, text: str | None = None) -> Any:
    body = text if text is not None else json.dumps({"dish_ids": dish_ids or []})
    return reply([text_block(body)], stop_reason="end_turn")


@dataclass
class FakeMessages:
    outcomes: list[Any] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if not self.outcomes:
            raise AssertionError("B5 test: more model calls than planned")
        return self.outcomes.pop(0)


class FakeModel:
    def __init__(self) -> None:
        self.messages = FakeMessages()


# --------------------------------------------------------------------------- fake Telegram


@dataclass
class FakeTelegram:
    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)
    next_message_id: int = 900

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        self.next_message_id += 1
        self.calls.append(("send_buttons", (chat_id, text, list(buttons), self.next_message_id)))
        return self.next_message_id

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        self.calls.append(("edit_message", (chat_id, message_id, text)))

    def mark(self) -> int:
        return len(self.calls)

    def since(self, mark: int, name: str | None = None) -> list[Any]:
        return [args for n, args in self.calls[mark:] if name is None or n == name]

    def outgoing_since(self, mark: int) -> list[tuple[str, Any]]:
        return [(n, a) for n, a in self.calls[mark:] if n != "answer_callback"]

    def texts_since(self, mark: int) -> list[str]:
        out = []
        for n, a in self.calls[mark:]:
            if n == "send_message":
                out.append(a[1])
            elif n == "send_buttons":
                out.append(a[1])
        return out


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    db_path: Path
    secret: str
    main_mod: Any
    proposals_mod: Any
    intent_mod: Any
    poller_mod: Any
    telegram_mod: Any
    llm_mod: Any
    clock_mod: Any
    swap_bot_mod: Any  # app.bot.swap, None until B5 builds it
    swap_mod: Any  # app.swap, None until B5 builds it
    ids: dict[str, int] = field(default_factory=dict)
    name_ta: dict[int, str] = field(default_factory=dict)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def snapshot(self) -> dict[str, list[tuple[Any, ...]]]:
        out: dict[str, list[tuple[Any, ...]]] = {}
        with sqlite3.connect(self.db_path) as conn:
            names = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for name in names:
                if name in UNCHANGED_EXEMPT:
                    continue
                cur = conn.execute(f'SELECT * FROM "{name}"')  # noqa: S608 (names from schema)
                out[name] = sorted(cur.fetchall(), key=repr)
        return out

    def events(self, etype: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY rowid").fetchall()
        out = []
        for row in rows:
            item = dict(row)
            if etype is not None and item["type"] != etype:
                continue
            payload = item["payload"]
            item["payload"] = json.loads(payload) if isinstance(payload, str) else payload
            out.append(item)
        return out

    def proposals(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM proposals ORDER BY created_at")]

    def proposal(self, pid: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
        assert row is not None, f"no proposals row {pid!r}"
        return dict(row)

    def add_note_excluding(self, item: str, effective_from: date) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES (?, 'exclude_item', ?, ?, ?, 'k')",
                (
                    f"synthetic note: no {item}",
                    json.dumps({"item": item}),
                    effective_from.isoformat(),
                    (TODAY + timedelta(days=10)).isoformat(),
                ),
            )


ITEMS = [
    # item, category, shelf_days, perishable, always_stocked
    ("lentils", "staples", 180, 0, 1),
    ("rice", "staples", 180, 0, 1),
    ("semolina", "staples", 180, 0, 1),
    ("tamarind", "staples", 180, 0, 1),
    ("flour", "staples", 180, 0, 1),
    ("oil", "staples", 180, 0, 1),
    ("cloudleaf", "vegetables", 25, 1, 0),
    ("sunroot", "vegetables", 25, 1, 0),
    ("bramblebean", "vegetables", 5, 1, 0),
]


def _seed(db_path: Path) -> dict[str, int]:
    with sqlite3.connect(db_path) as conn:
        ids = {name: i for name, i in conn.execute("SELECT name_en, id FROM dishes")}
        for row in ITEMS:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, ?, ?, ?, ?)",
                row,
            )
        far = (TODAY + timedelta(days=20)).isoformat()  # after the next shop: never urgent
        bought = (TODAY - timedelta(days=1)).isoformat()
        for item in ("cloudleaf", "sunroot"):
            conn.execute(
                "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status)"
                " VALUES (?, 1, 'kg', ?, ?, 'in_stock')",
                (item, bought, far),
            )
        # bramblebean: tracked, no pantry row -> rule 2.
        conn.execute(
            "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
            " VALUES ('synthetic note: no sunroot', 'exclude_item', ?, ?, ?, 'k')",
            (
                json.dumps({"item": "sunroot"}),
                (TODAY - timedelta(days=1)).isoformat(),
                (TODAY + timedelta(days=10)).isoformat(),
            ),
        )
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (1, ?, 'week_plan', '{}')",
            ((T0 - timedelta(days=1)).isoformat(),),
        )
        for slot, pos, dish in (
            ("lunch", 0, "Quillberry Kootu"),
            ("lunch", 1, "Dorai Poriyal"),
            ("dinner", 0, "Hollow Pongal"),
        ):
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version, "
                "locked, status, reason) VALUES (?, ?, ?, ?, 1, 1, 0, 'planned', 'variety')",
                (D_ISO, slot, pos, ids[dish]),
            )
    return ids


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    secret = secrets.token_hex(32)
    monkeypatch.setenv(DB_ENV, str(db_path))
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(tmp_path / "media"))
    (tmp_path / "media").mkdir()
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        main = importlib.import_module("app.main")
        from fastapi.testclient import TestClient

        with TestClient(main.app):
            pass  # startup applies every migration
    except ImportError as exc:
        pytest.fail(f"B5: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env={**os.environ, DB_ENV: str(db_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"B5 setup: catalog import failed: {result.stderr[-500:]}"
    ids = _seed(db_path)
    with sqlite3.connect(db_path) as conn:
        name_ta = {i: ta for i, ta in conn.execute("SELECT id, name_ta FROM dishes")}

    def optional(name: str) -> Any:
        try:
            return importlib.import_module(name)
        except ImportError:
            return None

    return Env(
        db_path,
        secret,
        main,
        importlib.import_module("app.bot.proposals"),
        importlib.import_module("app.bot.intent"),
        importlib.import_module("app.bot.poller"),
        importlib.import_module("app.bot.telegram"),
        importlib.import_module("app.llm"),
        importlib.import_module("app.clock"),
        optional("app.bot.swap"),
        optional("app.swap"),
        ids,
        name_ta,
    )


@dataclass
class Bot:
    env: Env
    model: FakeModel
    telegram: FakeTelegram
    poller: Any
    proposals: Any
    swaps: Any
    next_update: int = 100

    def _poll(self, update: Any, at: datetime) -> None:
        self.telegram.batches.append([update])
        with self.env.clock_mod.frozen(at):
            fetched = asyncio.run(self.poller.poll_once(timeout=0))
        assert fetched == 1

    def say(
        self,
        payload: dict[str, Any],
        *,
        role: str = "k",
        at: datetime = T0,
        then: list[Any] | None = None,
        text: str = "please change that meal",
    ) -> None:
        """One household message; the fake model answers with this choose_action input, then
        with each reply in `then` for later calls (the swap_preference call)."""
        self.model.messages.outcomes.append(reply([tool_use(payload)]))
        self.model.messages.outcomes.extend(then or [])
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role],
            chat_type="private",
            text=text,
            sent_at=at,
        )
        self.next_update += 1
        self._poll(update, at)

    def tap(
        self,
        data: str,
        *,
        role: str = "k",
        at: datetime = T0 + timedelta(minutes=5),
        chat_id: int | None = None,
    ) -> None:
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role] if chat_id is None else chat_id,
            chat_type="private",
            text=None,
            sent_at=at,
            callback_id=f"cbq-b5-{self.next_update}",
            callback_data=data,
        )
        self.next_update += 1
        self._poll(update, at)

    def buttons_since(self, mark: int) -> list[tuple[int, str, list[tuple[str, str]], int]]:
        return [
            (chat, text, [tuple(b) for b in buttons], mid)
            for chat, text, buttons, mid in self.telegram.since(mark, "send_buttons")
        ]

    def proposal_message(self, mark: int = 0) -> tuple[int, str, str, int]:
        """The last Confirm/Cancel message since mark: (chat, text, proposal id, message id)."""
        for chat, text, buttons, mid in reversed(self.buttons_since(mark)):
            if buttons and buttons[0][1].startswith("c:"):
                return chat, text, buttons[0][1][2:], mid
        raise AssertionError(
            "B2: no proposal (Confirm/Cancel buttons) was sent; bot said: "
            f"{self.telegram.texts_since(mark)!r}"
        )

    def offer_message(self, mark: int = 0) -> tuple[str, list[tuple[str, str]]]:
        """The last option-buttons message since mark: (text, buttons)."""
        for _chat, text, buttons, _mid in reversed(self.buttons_since(mark)):
            if buttons and buttons[0][1].startswith("s:"):
                return text, buttons
        raise AssertionError(
            "B5: no option buttons (s:...) were sent; bot said: "
            f"{self.telegram.texts_since(mark)!r}"
        )


def make_bot(env: Env) -> Bot:
    model = FakeModel()
    llm = env.llm_mod.LLM(env.db_path, model, month_cap_usd=14.0)
    telegram = FakeTelegram()
    users = env.poller_mod.load_users(BOT_USERS_RAW)
    proposals = env.proposals_mod.Proposals(env.db_path, telegram, users)
    swaps = None
    handlers = dict(proposals.handlers())
    if env.swap_bot_mod is not None:
        swaps = env.swap_bot_mod.Swaps(env.db_path, telegram, proposals, llm=llm)
        handlers = dict(proposals.handlers())
        if "swap_meal" not in handlers and env.swap_mod is not None:
            proposals.register(env.swap_mod.SPEC)
            handlers = dict(proposals.handlers())
        handlers["swap_meal"] = swaps.handler

    async def on_callback(user: Any, data: str) -> None:
        if swaps is not None and (data.startswith("s:") or data.startswith("m:")):
            result = swaps.on_callback(user, data)
        else:
            result = proposals.on_callback(user, data)
        if inspect.isawaitable(result):
            await result

    intent = env.intent_mod.Intent(env.db_path, llm, telegram, handlers=handlers)
    poller = env.poller_mod.Poller(
        env.db_path, telegram, users, on_text=intent.on_text, on_callback=on_callback
    )
    return Bot(env, model, telegram, poller, proposals, swaps)


def lifetime(env: Env) -> timedelta:
    return as_td(env.proposals_mod.LIFETIME)


def change_events(env: Env) -> list[dict[str, Any]]:
    return [e for e in env.events() if e["type"] in CHANGE_EVENTS]


def label(env: Env, name: str) -> str:
    return f"{name} ({env.name_ta[env.ids[name]]})"


def passing_ids(env: Env) -> set[int]:
    return {env.ids[n] for n in PASSING_MAINS}


def offered_mains(buttons: list[tuple[str, str]]) -> list[int]:
    out = []
    for rank, (_label, data) in enumerate(buttons, start=1):
        m = OFFER_DATA.match(data)
        assert m, f"8.6 Buttons: callback data {data!r} is not s:<YYYYMMDD><l|d>:<id>:<rank>"
        assert len(data.encode()) <= 30, "8.6: callback data at most 30 bytes"
        assert m.group(1) == D.strftime("%Y%m%d")
        assert int(m.group(4)) == rank, "8.6: rank is the button's place in the row"
        out.append(int(m.group(3)))
    return out


def week_slot(env: Env, day: str, slot: str) -> tuple[int, list[dict[str, Any]]]:
    from fastapi.testclient import TestClient

    with TestClient(
        env.main_mod.app, base_url="https://testserver", follow_redirects=False
    ) as client:
        pair = client.get(f"/k/{env.secret}")
        assert pair.status_code == 303, f"W5 setup: pairing answered {pair.status_code}"
        response = client.get("/kitchen/week.json")
    assert response.status_code == 200, f"W5: week.json answered {response.status_code}"
    body = response.json()
    days = {d["date"]: d for d in body["days"]}
    assert day in days, f"W5 setup: {day} not in week.json window {sorted(days)}"
    return body["version"], days[day][slot]


# --------------------------------------------------------------------------- B3


RULE_CASES: dict[str, tuple[str, str]] = {
    # case: (named dish, the sentence that names the rule, tech-design 8.6 refusal_text)
    "rule_2_not_in_stock": ("Bramble Curry", f"No bramblebean in stock on {LONG_D}."),
    "rule_3_repeat_gap": (
        "Hollow Pongal",
        "Hollow Pongal was planned too recently (it needs 3 cook days between).",
    ),
    "rule_5_wrong_slot": ("Ember Dosa", "Ember Dosa isn't a lunch dish."),
    "rule_6_note": ("Sunroot Fry", "A note says no sunroot."),
}


@pytest.mark.parametrize("case", sorted(RULE_CASES))
def test_B3_named_dish_breaking_a_rule_gets_no_proposal_and_up_to_3_that_pass(
    env: Env, case: str
) -> None:
    dish, sentence = RULE_CASES[case]
    bot = make_bot(env)
    before = env.snapshot()

    bot.say(swap(dish=dish))

    assert env.proposals() == [], f"B3: a proposal was stored for {dish}, which breaks a rule"
    assert env.snapshot() == before, "B3: a refused swap changed something"
    assert change_events(env) == [] and env.events("bot_proposal") == []
    assert not [b for b in bot.buttons_since(0) if b[2] and b[2][0][1].startswith("c:")], (
        "B3: Confirm buttons were sent for a dish that breaks a rule"
    )
    text, buttons = bot.offer_message()
    assert text == f"{sentence} These pass instead:", (
        f"B3 / 8.6: the reply names the rule; got {text!r}"
    )
    mains = offered_mains(buttons)
    assert len(mains) == 3, f"B3: 5 dishes pass, so 3 are offered; got {len(mains)}"
    assert len(set(mains)) == len(mains), "B3: an option is offered twice"
    assert set(mains) <= passing_ids(env), (
        f"B3: an offered dish does not pass every rule: {sorted(set(mains) - passing_ids(env))}"
    )
    assert env.ids[dish] not in mains and env.ids["Quillberry Kootu"] not in mains
    msgs = env.events("bot_message")
    assert len(msgs) == 1 and msgs[0]["payload"].get("rules_refused") is True, (
        "prd 8.1 / 8.6: a dish refused by the rules is logged on bot_message as rules_refused"
    )
    assert msgs[0]["payload"]["action"] == "swap_meal"


def test_B3_side_that_does_not_go_with_the_main_is_refused(env: Env) -> None:
    """Rule 8: Pelu Chutney (a chutney side) can't go with Quillberry Kootu (no side kind)."""
    bot = make_bot(env)
    before = env.snapshot()

    bot.say(swap(dish="Pelu Chutney"))

    assert env.proposals() == [] and env.snapshot() == before
    assert bot.telegram.texts_since(0) == ["Pelu Chutney doesn't go with Quillberry Kootu."], (
        "8.6: side_kind refusal, the sentence only"
    )


def test_B3_rule_broken_after_proposal_is_not_applied_at_confirm(env: Env) -> None:
    """8.6 Confirm recheck: a note since the proposal makes the swap break rule 6."""
    bot = make_bot(env)
    bot.say(swap(dish="Cloudleaf Kuzhambu"))
    _chat, text, pid, mid = bot.proposal_message()
    env.add_note_excluding("cloudleaf", TODAY)
    before = env.snapshot()
    mark = bot.telegram.mark()

    bot.tap(f"c:{pid}")

    assert env.snapshot() == before, "B3: a swap that now breaks a rule was applied"
    assert env.events("meal_swapped") == []
    assert env.proposal(pid)["outcome"] == "stale", "8.6: recheck refusal -> outcome stale"
    assert (K_CHAT, mid, f"Not applied: {text}") in bot.telegram.since(mark, "edit_message")
    assert "A note says no cloudleaf." in " ".join(bot.telegram.texts_since(mark)), (
        "8.6: the refusal is sent"
    )
    assert not [b for b in bot.buttons_since(mark) if b[2] and b[2][0][1].startswith("c:")], (
        "8.6: no re-proposal after a recheck refusal"
    )


# --------------------------------------------------------------------------- W5


def test_W5_confirmed_swap_shows_in_week_json_and_logs_meal_swapped(env: Env) -> None:
    bot = make_bot(env)
    version_before, lunch_before = week_slot(env, D_ISO, "lunch")
    assert [d["dish_id"] for d in lunch_before] == [
        env.ids["Quillberry Kootu"],
        env.ids["Dorai Poriyal"],
    ], "W5 setup: the seeded lunch"
    _v, dinner_before = week_slot(env, D_ISO, "dinner")

    bot.say(swap(dish="Marrow Rice"))
    _chat, _text, pid, _mid = bot.proposal_message()
    bot.tap(f"c:{pid}")

    version_after, lunch_after = week_slot(env, D_ISO, "lunch")
    assert [d["dish_id"] for d in lunch_after] == [env.ids["Marrow Rice"]], (
        "W5: week.json shows the new dish (and not the old side, which Marrow Rice doesn't take)"
    )
    assert lunch_after[0]["name_ta"] == env.name_ta[env.ids["Marrow Rice"]]
    assert version_after > version_before, "8.3 / 8.6: a swap makes a new plan version"
    _v, dinner_after = week_slot(env, D_ISO, "dinner")
    assert dinner_after == dinner_before, "W5: the other slot is unchanged"

    swapped = env.events("meal_swapped")
    assert len(swapped) == 1, "W5: one meal_swapped event"
    p = swapped[0]["payload"]
    assert p["date"] == D_ISO and p["slot"] == "lunch"
    assert p["from_dish"] == env.ids["Quillberry Kootu"] and p["to_dish"] == env.ids["Marrow Rice"]
    assert p["via"] == "bot", "W5: meal_swapped via = bot"
    assert p.get("offered_rank") is None, "8.6: a named dish has offered_rank null"
    assert swapped[0]["device_role"] == "household"


def test_W5_swap_to_a_main_that_needs_a_side_shows_main_and_side(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Ravo Cakes"))
    _chat, text, pid, _mid = bot.proposal_message()
    assert text == (
        f"Swap {LONG_D} lunch: {label(env, 'Quillberry Kootu')}, {label(env, 'Dorai Poriyal')}"
        f" → {label(env, 'Ravo Cakes')}, {label(env, 'Pelu Chutney')}?"
    ), "8.6: the proposal names the side the new main needs (rule 8)"
    bot.tap(f"c:{pid}")

    _version, lunch = week_slot(env, D_ISO, "lunch")
    assert [d["dish_id"] for d in lunch] == [env.ids["Ravo Cakes"], env.ids["Pelu Chutney"]], (
        "W5: week.json shows the new main and its chutney side"
    )
    swapped = env.events("meal_swapped")
    assert len(swapped) == 1 and swapped[0]["payload"]["via"] == "bot"
    assert swapped[0]["payload"]["to_dish"] == env.ids["Ravo Cakes"]


# --------------------------------------------------------------------------- B2 (swap_meal)


def test_B2_swap_named_dish_makes_proposal_and_no_change(env: Env) -> None:
    bot = make_bot(env)
    before = env.snapshot()

    bot.say(swap(dish="Marrow Rice"))

    assert env.snapshot() == before, "B2: proposing a swap changed something"
    assert change_events(env) == [] and env.events("bot_proposal") == [], (
        "8.4: no event at proposing"
    )
    chat, text, pid, mid = bot.proposal_message()
    assert chat == K_CHAT
    assert text == (
        f"Swap {LONG_D} lunch: {label(env, 'Quillberry Kootu')}, {label(env, 'Dorai Poriyal')}"
        f" → {label(env, 'Marrow Rice')}?"
    ), "8.6: the proposal text is written by code from the stored fields"
    rows = env.proposals()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == pid and row["action"] == "swap_meal" and row["message_id"] == mid
    assert row["role"] == "k" and row["chat_ref"] == "k"
    assert row["touched_row"] == f"meal:{D_ISO}:lunch"
    assert row["row_version"] == 2, "8.4: sum of row_version over the slot's rows (main + side)"
    assert row["outcome"] is None
    fields = json.loads(row["fields"])
    assert fields["date"] == D_ISO and fields["slot"] == "lunch"
    assert fields["main"] == env.ids["Marrow Rice"] and fields["side"] is None
    assert fields["from_main"] == env.ids["Quillberry Kootu"]
    assert fields["from_side"] == env.ids["Dorai Poriyal"]
    assert fields["offered_rank"] is None


def test_B2_swap_confirm_applies_once_and_double_tap_does_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Tamarind Rasam"))
    _chat, _text, pid, mid = bot.proposal_message()
    mark = bot.telegram.mark()

    bot.tap(f"c:{pid}")

    assert env.proposal(pid)["outcome"] == "confirmed"
    assert len(env.events("meal_swapped")) == 1, "B2: Confirm applies the swap"
    done = f"Swapped {LONG_D} lunch to {label(env, 'Tamarind Rasam')}."
    assert (K_CHAT, mid, done) in bot.telegram.since(mark, "edit_message"), (
        "8.6: the message is edited to the done text"
    )
    assert [e["payload"]["outcome"] for e in env.events("bot_proposal")] == ["confirmed"]

    after = env.snapshot()
    events_after = len(env.events())
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", at=T0 + timedelta(minutes=6))

    assert env.snapshot() == after, "B2: a second tap changed something"
    assert len(env.events()) == events_after, "B2: a second tap wrote an event"
    assert bot.telegram.outgoing_since(mark) == [], "B2: a second tap got a reply"


def test_B2_swap_cancel_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Fennel Upma"))
    _chat, text, pid, mid = bot.proposal_message()
    before = env.snapshot()
    mark = bot.telegram.mark()

    bot.tap(f"x:{pid}")

    assert env.snapshot() == before and change_events(env) == []
    assert env.proposal(pid)["outcome"] == "cancelled"
    assert (K_CHAT, mid, f"Cancelled: {text}") in bot.telegram.since(mark, "edit_message")


def test_B2_swap_tap_after_expires_at_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Fennel Upma"))
    _chat, _text, pid, _mid = bot.proposal_message()
    before = env.snapshot()

    bot.tap(f"c:{pid}", at=T0 + lifetime(env) + timedelta(minutes=1))

    assert env.snapshot() == before and change_events(env) == []
    assert env.proposal(pid)["outcome"] == "expired"


def test_B2_swap_tap_from_the_other_user_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Fennel Upma"))
    _chat, _text, pid, _mid = bot.proposal_message()
    before = env.snapshot()
    mark = bot.telegram.mark()

    bot.tap(f"c:{pid}", role="w")

    assert env.snapshot() == before and change_events(env) == []
    assert env.proposal(pid)["outcome"] is None
    assert bot.telegram.outgoing_since(mark) == []

    bot.tap(f"c:{pid}", at=T0 + timedelta(minutes=7))  # control: the right user still can
    assert len(env.events("meal_swapped")) == 1


def test_B2_swap_tap_from_another_chat_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(swap(dish="Fennel Upma"))
    _chat, _text, pid, _mid = bot.proposal_message()
    before = env.snapshot()
    mark = bot.telegram.mark()

    bot.tap(f"c:{pid}", chat_id=W_CHAT)  # k's user ID, but not k's private chat

    assert env.snapshot() == before and change_events(env) == []
    assert env.proposal(pid)["outcome"] is None
    assert bot.telegram.since(mark) == [], "B1: an update from another chat is dropped"


def _user_text(request: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in request.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
    return "\n".join(parts)


def test_B2_swap_preference_offers_model_picks_then_proposal_and_confirm(env: Env) -> None:
    bot = make_bot(env)
    cloud, fennel = env.ids["Cloudleaf Kuzhambu"], env.ids["Fennel Upma"]
    # The model picks Cloudleaf, an id that isn't a candidate, Cloudleaf again, then Fennel.
    pick = preference_reply([cloud, env.ids["Bramble Curry"], cloud, fennel])
    before = env.snapshot()

    bot.say(swap(preference="something lighter"), then=[pick])

    assert env.snapshot() == before and env.proposals() == [], "B2: offering changes nothing"
    created = bot.model.messages.created
    assert len(created) == 2, "prd 5.7: a preference makes a second model call (one only)"
    second = created[1]
    assert not second.get("tools"), "8.6: the preference call has no tools"
    user_text = _user_text(second)
    m = re.search(r"<swap_data>(.*?)</swap_data>", user_text, re.S)
    assert m, "8.6: the preference call's user message is one <swap_data> JSON block"
    data = json.loads(html.unescape(m.group(1)))
    assert data["preference"] == "something lighter" and data["slot"] == "lunch"
    assert data["date"] == D_ISO
    sent_ids = {c["id"] for c in data["candidates"]}
    assert sent_ids == passing_ids(env), (
        "8.6: the model sees exactly the mains that pass every rule (POOL_LIMIT 15 > 5)"
    )

    text, buttons = bot.offer_message()
    assert text == f"For {LONG_D} lunch, try:"
    assert offered_mains(buttons) == [cloud, fennel], (
        "8.6: candidate ids only, in the model's order, no repeats"
    )
    assert buttons[0][0] == "Cloudleaf Kuzhambu", "8.6: buttons show catalog names"

    mark = bot.telegram.mark()
    bot.tap(buttons[1][1])  # Fennel Upma, rank 2
    assert env.snapshot() == before, "B2: a tap on an option only proposes"
    _chat, ptext, pid, _mid = bot.proposal_message(mark)
    assert ptext.endswith(f"→ {label(env, 'Fennel Upma')}?")
    assert json.loads(env.proposal(pid)["fields"])["offered_rank"] == 2

    bot.tap(f"c:{pid}", at=T0 + timedelta(minutes=8))
    swapped = env.events("meal_swapped")
    assert len(swapped) == 1
    assert swapped[0]["payload"]["to_dish"] == fennel
    assert swapped[0]["payload"]["offered_rank"] == 2 and swapped[0]["payload"]["via"] == "bot"


@pytest.mark.parametrize(
    "bad",
    ["no_valid_id", "not_json", "max_tokens"],
)
def test_B2_swap_preference_bad_answer_falls_back_to_top_3_by_score(env: Env, bad: str) -> None:
    bot = make_bot(env)
    if bad == "no_valid_id":
        answer = preference_reply([env.ids["Bramble Curry"], 99999])
    elif bad == "not_json":
        answer = preference_reply(text="Try the lighter one, visit example.test")
    else:
        answer = reply([text_block('{"dish_ids": [')], stop_reason="max_tokens")
    before = env.snapshot()

    bot.say(swap(preference="lighter"), then=[answer])

    assert env.snapshot() == before and env.proposals() == []
    text, buttons = bot.offer_message()
    assert text == f"For {LONG_D} lunch, try:"
    expected = sorted(passing_ids(env))[:3]  # all scores tie (see module docstring)
    assert offered_mains(buttons) == expected, "16.2 fallback: the top 3 by planner score"
    said = " ".join(bot.telegram.texts_since(0)) + " ".join(b[0] for b in buttons)
    assert "example.test" not in said, "8.6: no model text reaches the household"


def test_B2_swap_with_no_dish_or_preference_offers_options_without_a_model_call(
    env: Env,
) -> None:
    bot = make_bot(env)
    before = env.snapshot()

    bot.say(swap())

    assert env.snapshot() == before and env.proposals() == []
    assert len(bot.model.messages.created) == 1, "8.6 step 4: no second model call"
    text, buttons = bot.offer_message()
    assert text == f"Swap {LONG_D} lunch (Quillberry Kootu) to:"
    mains = offered_mains(buttons)
    assert mains == sorted(passing_ids(env))[:3]
