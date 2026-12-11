"""B8 skip_meal / unskip_meal (GitHub issue #35, specs/issues.md B8).

Criteria (prd 12):
    B13  skip_meal on Wednesday lunch -> proposal; Confirm marks only that slot skipped, dinner
         unchanged, the day still counts if dinner is cooked; unskip_meal restores and replans
         the slot if its dishes now fail a rule.
    B2   (extended to skip_meal and unskip_meal) a mocked model result produces a proposal and no
         change; Confirm applies it once (a second tap does nothing); Cancel, a tap after
         expires_at, and a tap from the other user or another chat don't (G4).

Interface contract: specs/tech-design.md 8.4 (the `ProposalSpec` framework every write action
uses; B8 adds skip_meal and unskip_meal), 8.2 (the actions and their fields: date, slot, reason
optional; date window today to today + 7, not a Sunday), 8.1 (poller and Telegram client), 4
(tables), 5.1 (`v_counted_days`, `v_followed_days`), 6.3 (`app.rules`: `load_context`, `check`,
`Meal`), 6.1 (clock), prd 5.7 (skip_meal / unskip_meal row), prd 8.1 (events). These tests use
only those names: `app.bot.proposals` (`Proposals`, `LIFETIME`, `EXPIRED_TAP`, `long_day`),
`app.bot.intent.Intent`, `app.llm.LLM`, `app.bot.poller.Poller` / `load_users`,
`app.bot.telegram.Update`, `app.clock.frozen`, `app.events.record`, `app.rules`, and the
`proposals`, `meals`, `days`, `plans`, `items`, `notes` and `events` tables and the V1 views.

Test-author choices where the contract is open (stated so a reviewer can check them):
- The harness is B3's (acceptance/test_b3_proposals.py): every message and tap goes through B1's
  `Poller` wired to `Intent(handlers=Proposals(...).handlers())` and `Proposals.on_callback`,
  with F3's real `LLM` over a fake SDK client and a fake Telegram client.
- skip_meal and unskip_meal are `meal` specs (8.4): `touched_row` `meal:YYYY-MM-DD:<slot>`, its
  version the sum of `row_version` over that slot's `meals` rows.
- 8.4 fixes no text for these two actions. The tests ask only that the proposal text names the
  day as `long_day` writes it and the slot; that the skip text says "skip" (not "unskip") and the
  unskip text says "unskip"; and that Confirm edits the proposal message to a different (done)
  text that also names the day and slot.
- "Marks the slot skipped" is read from `meals`: every row of the slot gets `status = 'skipped'`
  and `row_version + 1`, once (as set_meal_status does, 8.4). "Restores" is: every row of the
  slot is back to `status = 'planned'`, the same dishes when they still pass every rule.
- "The day still counts" is read from V1's views (tech-design 5.1), after a told-the-cook answer
  for that day is recorded through F2's `events.record`: `v_counted_days.counted = 1` and
  `v_followed_days.followed = 1` for an answer of `no`. The restore check also reads the view:
  with both slots of a day skipped and then one unskipped, the day counts again.
- "Replans the slot if its dishes now fail a rule": an `exclude_item` note (prd 5.2 rule 6) is
  added for the skipped main's only item while the slot is skipped. After the unskip Confirm the
  slot's non-skipped rows have a main (position 0), no dish of the slot uses the excluded item,
  and `rules.check` over every non-skipped meal of the plan finds no violation. How the replan is
  stored (and whether it asks the model) is left to the builder: any model call beyond the one
  `bot_intent` call per message gets an unreadable text answer, which P2 treats as `bad_output`
  and code-fills (tech-design 6.5).
- Every catalog item is a staple (`always_stocked = 1`), so rule 2 (stock) and rule 4
  (perishables) can't fail and the only rule the replan has to answer is the note.
- Today is Tue 15 Dec 2026 IST. The plan covers Mon 14 to Thu 17 Dec; Thu 17 lunch is seeded as
  skipped ahead of time (for unskip_meal).

Every model and Telegram call goes to a fake; no network (the H7 plugin would fail the run).
Dish and item names below are invented; Telegram IDs are small invented numbers.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
REPO_ROOT = Path(__file__).resolve().parent.parent
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
CATALOG = Path(__file__).resolve().parent / "fixtures" / "b13" / "catalog.json"

# Synthetic allow-list (invented small IDs; never real ones).
K_USER, K_CHAT = 4131, 5131
W_USER, W_CHAT = 4132, 5232
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)
CHAT_OF = {"k": K_CHAT, "w": W_CHAT}
USER_OF = {"k": K_USER, "w": W_USER}

T0 = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)  # Tue 15 Dec 2026, 10:00 IST
WED = "2026-12-16"
THU = "2026-12-17"
WED_8PM_IST = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)  # Wed 16 Dec, 20:30 IST

# The seeded plan: (date, slot) -> main dish (English name). No sides (untagged mains, rule 8).
PLAN = {
    ("2026-12-14", "lunch"): "Quillberry Kootu",
    ("2026-12-14", "dinner"): "Hollowbean Dosa",
    ("2026-12-15", "lunch"): "Lumenleaf Kuzhambu",
    ("2026-12-15", "dinner"): "Frostgrain Upma",
    (WED, "lunch"): "Ambermoss Sambar",
    (WED, "dinner"): "Ember Idli",
    (THU, "lunch"): "Cinderpod Rasam",
    (THU, "dinner"): "Saltreed Poha",
}
SKIPPED_AHEAD = {(THU, "lunch")}  # status 'skipped', row_version 2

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
CHANGE_EVENTS = {
    "day_skipped",
    "meal_status_set",
    "meal_swapped",
    "plan_generated",
    "note_added",
    "bot_push",
}


def raw(action: str, **fields: Any) -> dict[str, Any]:
    """A tool input as the strict schema shapes it: every field present, "" or 0 unless given."""
    out: dict[str, Any] = {"action": action}
    for name in FIELDS:
        out[name] = 0 if name in NUMERIC else ""
    out.update(fields)
    return out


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


@dataclass
class FakeMessages:
    """Queued intent replies; any further call (a replan, if the builder asks the model) gets an
    unreadable text answer, which P2 reads as bad_output and code-fills (tech-design 6.5)."""

    outcomes: list[Any] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if self.outcomes:
            return self.outcomes.pop(0)
        return reply([SimpleNamespace(type="text", text="no plan here")], stop_reason="end_turn")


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
        """Everything the bot did since mark, except the poller's own callback answers."""
        return [(n, a) for n, a in self.calls[mark:] if n != "answer_callback"]


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    db_path: Path
    dish_ids: dict[str, int]
    proposals_mod: Any
    intent_mod: Any
    poller_mod: Any
    telegram_mod: Any
    llm_mod: Any
    clock_mod: Any
    events_mod: Any
    rules_mod: Any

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

    def meal_rows(self, day: str, slot: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT position, dish_id, status, row_version, locked FROM meals "
                    "WHERE date = ? AND slot = ? ORDER BY position",
                    (day, slot),
                )
            ]

    def all_meal_rows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT date, slot, position, dish_id, status, row_version, plan_version, "
                    "locked FROM meals ORDER BY date, slot, position"
                )
            ]

    def day_row(self, day: str) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM days WHERE date = ?", (day,)).fetchone()
        return None if row is None else dict(row)

    def view(self, name: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            found = conn.execute(
                "SELECT type FROM sqlite_master WHERE name = ?", (name,)
            ).fetchone()
            assert found is not None and found[0] == "view", f"V1 view {name} missing"
            return [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]  # noqa: S608

    def record_told_cook(self, day: str, answer: str, at: datetime) -> None:
        """The 8 PM button answer for `day` (prd 8.1 told_cook_answered), stored by F2."""
        raw_event = {
            "event_id": str(uuid.uuid4()),
            "type": "told_cook_answered",
            "device_role": "household",
            "app_version": "0.0.0-test",
            "device_ts": at.isoformat(),
            "payload": {"date": day, "answer": answer, "previous_answer": None, "via": "button"},
        }
        conn = sqlite3.connect(self.db_path)
        try:
            with self.clock_mod.frozen(at), conn:
                assert self.events_mod.record(conn, raw_event) is True
        finally:
            conn.close()

    def add_exclude_item_note(self, item: str, effective_from: str) -> None:
        """An open `exclude_item` note (prd 5.2 rule 6; payload as tech-design 6.3)."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on, "
                "created_by_role) VALUES (?, 'exclude_item', ?, ?, NULL, 'k')",
                ("synthetic note: none of this item", json.dumps({"item": item}), effective_from),
            )


def _seed(db_path: Path) -> dict[str, int]:
    with sqlite3.connect(db_path) as conn:
        ids = dict(conn.execute("SELECT name_en, id FROM dishes"))
        items: set[str] = set()
        for (main_items,) in conn.execute("SELECT main_items FROM dishes"):
            items.update(json.loads(main_items))
        for item in sorted(items):  # every item a staple: rules 2 and 4 can't fail
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked) "
                "VALUES (?, 'staple', NULL, 0, 1) "
                "ON CONFLICT(item) DO UPDATE SET perishable = 0, always_stocked = 1",
                (item,),
            )
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (1, ?, 'week_plan', '{}')",
            ("2026-12-13T15:30:00+00:00",),
        )
        for (day, slot), dish in PLAN.items():
            skipped = (day, slot) in SKIPPED_AHEAD
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version, "
                "locked, status, reason) VALUES (?, ?, 0, ?, 1, ?, 0, ?, 'variety')",
                (day, slot, ids[dish], 2 if skipped else 1, "skipped" if skipped else "planned"),
            )
    return ids


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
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
            pass  # startup applies every migration
    except ImportError as exc:
        pytest.fail(f"B13: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env={**os.environ, DB_ENV: str(db_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"B13 setup: catalog import failed: {result.stderr[-500:]}"
    ids = _seed(db_path)
    return Env(
        db_path,
        ids,
        importlib.import_module("app.bot.proposals"),
        importlib.import_module("app.bot.intent"),
        importlib.import_module("app.bot.poller"),
        importlib.import_module("app.bot.telegram"),
        importlib.import_module("app.llm"),
        importlib.import_module("app.clock"),
        importlib.import_module("app.events"),
        importlib.import_module("app.rules"),
    )


@dataclass
class Bot:
    env: Env
    model: FakeModel
    telegram: FakeTelegram
    poller: Any
    proposals: Any
    next_update: int = 300

    def _poll(self, update: Any, at: datetime) -> None:
        self.telegram.batches.append([update])
        with self.env.clock_mod.frozen(at):
            fetched = asyncio.run(self.poller.poll_once(timeout=0))
        assert fetched == 1

    def say(self, payload: dict[str, Any], *, role: str = "k", at: datetime = T0) -> None:
        """One household message; the fake model answers with this choose_action input."""
        self.model.messages.outcomes.append(reply([tool_use(payload)]))
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role],
            chat_type="private",
            text="please change that meal",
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
            callback_id=f"cbq-b13-{self.next_update}",
            callback_data=data,
        )
        self.next_update += 1
        self._poll(update, at)

    def last_buttons(self) -> tuple[int, str, list[tuple[str, str]], int]:
        sent = self.telegram.since(0, "send_buttons")
        assert sent, (
            "B13/B2: no proposal message (send_buttons) was sent; skip_meal and unskip_meal "
            "need a ProposalSpec registered on Proposals (tech-design 8.4)"
        )
        chat, text, buttons, mid = sent[-1]
        return chat, text, [tuple(b) for b in buttons], mid

    def last_pid(self) -> str:
        _chat, _text, buttons, _mid = self.last_buttons()
        data = buttons[0][1]
        assert data.startswith("c:")
        return data[2:]

    def propose_and_confirm(
        self, payload: dict[str, Any], *, role: str = "k", at: datetime = T0
    ) -> str:
        self.say(payload, role=role, at=at)
        pid = self.last_pid()
        self.tap(f"c:{pid}", role=role, at=at + timedelta(minutes=1))
        assert self.env.proposal(pid)["outcome"] == "confirmed", "Confirm did not apply"
        return pid


def make_bot(env: Env) -> Bot:
    model = FakeModel()
    llm = env.llm_mod.LLM(env.db_path, model, month_cap_usd=14.0)
    telegram = FakeTelegram()
    users = env.poller_mod.load_users(BOT_USERS_RAW)
    proposals = env.proposals_mod.Proposals(env.db_path, telegram, users)
    intent = env.intent_mod.Intent(env.db_path, llm, telegram, handlers=proposals.handlers())
    poller = env.poller_mod.Poller(
        env.db_path, telegram, users, on_text=intent.on_text, on_callback=proposals.on_callback
    )
    return Bot(env, model, telegram, poller, proposals)


def lifetime(env: Env) -> timedelta:
    return as_td(env.proposals_mod.LIFETIME)


def long_day(env: Env, day: str) -> str:
    return str(env.proposals_mod.long_day(date.fromisoformat(day)))


def outcomes(env: Env) -> list[str]:
    return [e["payload"]["outcome"] for e in env.events("bot_proposal")]


def change_events(env: Env) -> list[dict[str, Any]]:
    return [e for e in env.events() if e["type"] in CHANGE_EVENTS]


def by_date(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["date"]: r for r in rows}


def plan_violations(env: Env) -> list[Any]:
    """P1's rules.check over every non-skipped meal of the seeded week (tech-design 6.3)."""
    rules = env.rules_mod
    conn = sqlite3.connect(env.db_path)
    try:
        ctx = rules.load_context(conn, date(2026, 12, 14))
    finally:
        conn.close()
    meals = [
        rules.Meal(
            date.fromisoformat(r["date"]), r["slot"], r["position"], r["dish_id"], bool(r["locked"])
        )
        for r in env.all_meal_rows()
        if r["status"] != "skipped"
    ]
    return list(rules.check(meals, ctx))


# --------------------------------------------------------------------------- the two actions

SKIP_WED_LUNCH = raw("skip_meal", date=WED, slot="lunch", reason="eating out")
UNSKIP_THU_LUNCH = raw("unskip_meal", date=THU, slot="lunch")

# case: (tool input, date, slot, touched_row, recorded version, skip word)
WRITE_CASES: dict[str, tuple[dict[str, Any], str, str, str, int, str]] = {
    "skip_meal": (SKIP_WED_LUNCH, WED, "lunch", f"meal:{WED}:lunch", 1, "skip"),
    "unskip_meal": (UNSKIP_THU_LUNCH, THU, "lunch", f"meal:{THU}:lunch", 2, "unskip"),
}


def assert_names_day_and_slot(env: Env, text: str, day: str, slot: str, what: str) -> None:
    assert long_day(env, day) in text, f"{what} must name the day as long_day writes it: {text!r}"
    assert slot in text.lower(), f"{what} must name the slot: {text!r}"


def assert_applied(env: Env, case: str) -> None:
    """The change each action makes, exactly once."""
    if case == "skip_meal":
        rows = env.meal_rows(WED, "lunch")
        assert rows and all(r["status"] == "skipped" for r in rows), (
            f"B13: Confirm must mark Wed lunch skipped: {rows}"
        )
        assert all(r["row_version"] == 2 for r in rows), "B13: row_version + 1, once"
        assert rows[0]["dish_id"] == env.dish_ids["Ambermoss Sambar"], "skip keeps the dish"
    else:
        rows = env.meal_rows(THU, "lunch")
        assert rows and all(r["status"] == "planned" for r in rows), (
            f"B13: unskip_meal must restore Thu lunch to planned: {rows}"
        )
        assert rows[0]["dish_id"] == env.dish_ids["Cinderpod Rasam"], (
            "B13: a slot whose dishes still pass every rule is restored, not replanned"
        )
        assert all(r["row_version"] == 3 for r in rows), "B13: row_version + 1, once"
    for e in change_events(env):
        if e["type"] in {"meal_status_set", "meal_swapped"}:
            assert e["device_role"] == "household" and e["payload"].get("via") == "bot", (
                "prd 4.2: a bot change writes its events with via = bot"
            )


# --------------------------------------------------------------------------- B2 extended


def test_B2_skip_meal_and_unskip_meal_handlers_registered(env: Env) -> None:
    bot = make_bot(env)
    handlers = bot.proposals.handlers()
    missing = {"skip_meal", "unskip_meal"} - set(handlers)
    assert not missing, f"8.4: B8 registers a ProposalSpec for {sorted(missing)}"


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_write_action_makes_proposal_and_no_change(env: Env, case: str) -> None:
    payload, day, slot, touched, version, word = WRITE_CASES[case]
    bot = make_bot(env)
    before = env.snapshot()

    bot.say(payload)

    assert env.snapshot() == before, f"B2: proposing {case} changed something"
    assert change_events(env) == [] and env.events("bot_proposal") == [], (
        "8.4: no event at proposing (bot_proposal is written once, with the outcome)"
    )
    sends = bot.telegram.since(0, "send_buttons")
    assert len(sends) == 1, f"B2: {case} must produce exactly one proposal message"
    chat, text, buttons, mid = sends[0]
    assert chat == K_CHAT
    assert_names_day_and_slot(env, text, day, slot, "the proposal text")
    lowered = text.lower()
    if word == "skip":
        assert "skip" in lowered and "unskip" not in lowered, text
    else:
        assert "unskip" in lowered, text

    rows = env.proposals()
    assert len(rows) == 1
    row = rows[0]
    pid = row["id"]
    assert [tuple(b) for b in buttons] == [("Confirm", f"c:{pid}"), ("Cancel", f"x:{pid}")]
    assert row["role"] == "k" and row["chat_ref"] == "k", "8.4: role, never a Telegram ID"
    assert row["action"] == case
    stored = json.loads(row["fields"])
    assert stored["date"] == day and stored["slot"] == slot, "8.4: validated fields stored"
    assert row["touched_row"] == touched, "8.4: skip_meal / unskip_meal touch one meal"
    assert row["row_version"] == version, "8.4: the slot's summed row_version"
    assert row["message_id"] == mid and row["outcome"] is None
    created = datetime.fromisoformat(row["created_at"])
    expires = datetime.fromisoformat(row["expires_at"])
    assert created == T0 and expires - created == lifetime(env)


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_confirm_applies_once_and_double_tap_does_nothing(env: Env, case: str) -> None:
    payload, day, slot, _touched, _version, _word = WRITE_CASES[case]
    bot = make_bot(env)
    bot.say(payload)
    pid = bot.last_pid()
    _chat, text, _buttons, mid = bot.last_buttons()

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}")

    assert_applied(env, case)
    row = env.proposal(pid)
    assert row["outcome"] == "confirmed" and row["decided_at"] is not None
    assert [e["payload"] for e in env.events("bot_proposal")] == [
        {
            "proposal_id": pid,
            "action": case,
            "row_version": row["row_version"],
            "outcome": "confirmed",
        }
    ]
    edits = [t for c, m, t in bot.telegram.since(mark, "edit_message") if (c, m) == (K_CHAT, mid)]
    assert edits, "8.4: the proposal message is edited to the done text"
    done = edits[-1]
    assert done != text and not done.startswith(("Cancelled:", "Expired:", "Not applied:"))
    assert_names_day_and_slot(env, done, day, slot, "the done text")

    after_first = env.snapshot()
    events_first = len(env.events())
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", at=T0 + timedelta(minutes=6))  # double tap

    assert env.snapshot() == after_first, "B2/G4: a second tap changed something"
    assert len(env.events()) == events_first, "B2/G4: a second tap wrote an event"
    assert bot.telegram.outgoing_since(mark) == [], "8.4: a double tap gets no reply at all"


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_cancel_changes_nothing(env: Env, case: str) -> None:
    payload, *_ = WRITE_CASES[case]
    bot = make_bot(env)
    bot.say(payload)
    pid = bot.last_pid()
    _chat, text, _buttons, mid = bot.last_buttons()
    before = env.snapshot()

    mark = bot.telegram.mark()
    bot.tap(f"x:{pid}")

    assert env.snapshot() == before, "B2: Cancel changed something"
    assert change_events(env) == []
    assert env.proposal(pid)["outcome"] == "cancelled"
    assert outcomes(env) == ["cancelled"]
    assert (K_CHAT, mid, f"Cancelled: {text}") in bot.telegram.since(mark, "edit_message")

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", at=T0 + timedelta(minutes=6))  # Confirm after Cancel
    assert env.snapshot() == before, "B2: Confirm after Cancel applied the change"
    assert outcomes(env) == ["cancelled"]
    assert bot.telegram.outgoing_since(mark) == []


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_tap_after_expires_at_changes_nothing(env: Env, case: str) -> None:
    payload, *_ = WRITE_CASES[case]
    bot = make_bot(env)
    bot.say(payload)
    pid = bot.last_pid()
    _chat, text, _buttons, mid = bot.last_buttons()
    before = env.snapshot()

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", at=T0 + lifetime(env))  # now >= expires_at

    assert env.snapshot() == before, "B2: a tap after expires_at applied the change"
    assert change_events(env) == []
    assert env.proposal(pid)["outcome"] == "expired"
    assert outcomes(env) == ["expired"]
    assert (K_CHAT, mid, f"Expired: {text}") in bot.telegram.since(mark, "edit_message")
    assert (K_CHAT, env.proposals_mod.EXPIRED_TAP) in bot.telegram.since(mark, "send_message")


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_other_users_tap_changes_nothing(env: Env, case: str) -> None:
    payload, *_ = WRITE_CASES[case]
    bot = make_bot(env)
    bot.say(payload, role="k")
    pid = bot.last_pid()
    before = env.snapshot()

    for data in (f"c:{pid}", f"x:{pid}"):
        mark = bot.telegram.mark()
        bot.tap(data, role="w")
        assert bot.telegram.outgoing_since(mark) == [], "8.4: the other person's tap: no reply"
    assert env.snapshot() == before, "B2/G4: the other user's tap applied the change"
    assert env.proposal(pid)["outcome"] is None
    assert env.events("bot_proposal") == []

    bot.tap(f"c:{pid}", role="k", at=T0 + timedelta(minutes=7))  # control: still open for k
    assert_applied(env, case)


@pytest.mark.parametrize("case", sorted(WRITE_CASES))
def test_B2_tap_from_another_chat_changes_nothing(env: Env, case: str) -> None:
    payload, *_ = WRITE_CASES[case]
    bot = make_bot(env)
    bot.say(payload, role="k")
    pid = bot.last_pid()
    before = env.snapshot()

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", chat_id=W_CHAT)  # k's user ID, not k's private chat
    assert bot.telegram.since(mark) == [], "B1/B2: a tap from another chat is dropped"
    assert env.snapshot() == before
    assert env.proposal(pid)["outcome"] is None


# --------------------------------------------------------------------------- B13


def test_B13_skip_wednesday_lunch_marks_only_that_slot(env: Env) -> None:
    bot = make_bot(env)
    before_rows = {(r["date"], r["slot"], r["position"]): r for r in env.all_meal_rows()}
    wed_day_before = env.day_row(WED)

    bot.say(SKIP_WED_LUNCH)
    assert env.meal_rows(WED, "lunch")[0]["status"] == "planned", "B13: proposal changed it"
    pid = bot.last_pid()
    bot.tap(f"c:{pid}")
    assert env.proposal(pid)["outcome"] == "confirmed"

    after_rows = {(r["date"], r["slot"], r["position"]): r for r in env.all_meal_rows()}
    assert set(after_rows) == set(before_rows), "B13: meal rows added or removed"
    for key, row in after_rows.items():
        if key[:2] == (WED, "lunch"):
            assert row["status"] == "skipped", "B13: Wed lunch must be skipped"
            assert row["row_version"] == before_rows[key]["row_version"] + 1
            assert row["dish_id"] == before_rows[key]["dish_id"]
        else:
            assert row == before_rows[key], f"B13: only Wed lunch may change; {key} did"
    assert env.meal_rows(WED, "dinner")[0]["status"] == "planned", "B13: dinner unchanged"
    assert env.day_row(WED) == wed_day_before, "B13: skip_meal is not a day skip"
    assert env.events("day_skipped") == [], "B13: skip_meal writes no day_skipped"


def test_B13_day_still_counts_when_dinner_is_cooked(env: Env) -> None:
    bot = make_bot(env)
    bot.propose_and_confirm(SKIP_WED_LUNCH)
    env.record_told_cook(WED, "no", WED_8PM_IST)  # dinner cooked as planned

    counted = by_date(env.view("v_counted_days"))
    assert WED in counted, "V1 calendar should hold Wed 16 Dec"
    row = counted[WED]
    assert row["skipped"] == 0, "B13: one skipped meal is not a skipped day"
    assert row["slots_skipped"] == 1, (
        "B13: the skipped lunch must show in v_counted_days.slots_skipped (tech-design 5.1 reads "
        "the latest meal_status_set with status skipped)"
    )
    assert row["counted"] == 1, "B13: the day still counts when dinner is cooked"
    followed = by_date(env.view("v_followed_days"))[WED]
    assert followed["counted"] == 1 and followed["followed"] == 1


def test_B13_unskip_meal_restores_the_slot(env: Env) -> None:
    bot = make_bot(env)
    before = env.meal_rows(WED, "lunch")
    dinner_before = env.meal_rows(WED, "dinner")
    bot.propose_and_confirm(SKIP_WED_LUNCH)
    assert env.meal_rows(WED, "lunch")[0]["status"] == "skipped"

    bot.propose_and_confirm(
        raw("unskip_meal", date=WED, slot="lunch"), at=T0 + timedelta(minutes=10)
    )

    rows = env.meal_rows(WED, "lunch")
    assert [(r["position"], r["dish_id"]) for r in rows] == [
        (r["position"], r["dish_id"]) for r in before
    ], "B13: dishes that still pass every rule are restored, not replanned"
    assert all(r["status"] == "planned" for r in rows), "B13: unskip restores status planned"
    assert all(r["row_version"] == 3 for r in rows), "B13: skip then unskip: row_version 1 -> 3"
    assert env.meal_rows(WED, "dinner") == dinner_before, "B13: dinner unchanged"
    assert plan_violations(env) == []


def test_B13_unskip_meal_restores_the_day_count(env: Env) -> None:
    """Both meals skipped (day not counted), then lunch unskipped: the day counts again."""
    bot = make_bot(env)
    bot.propose_and_confirm(SKIP_WED_LUNCH)
    bot.propose_and_confirm(
        raw("skip_meal", date=WED, slot="dinner"), at=T0 + timedelta(minutes=10)
    )
    bot.propose_and_confirm(
        raw("unskip_meal", date=WED, slot="lunch"), at=T0 + timedelta(minutes=20)
    )
    env.record_told_cook(WED, "no", WED_8PM_IST)

    row = by_date(env.view("v_counted_days"))[WED]
    assert row["slots_skipped"] == 1, (
        "B13: after unskip_meal the analytics must no longer read Wed lunch as skipped "
        "(tech-design 5.1: the latest meal_status_set for the slot)"
    )
    assert row["counted"] == 1, "B13: one meal cooked again -> the day counts"


def test_B13_unskip_meal_replans_a_slot_whose_dishes_now_fail_a_rule(env: Env) -> None:
    bot = make_bot(env)
    assert plan_violations(env) == [], "fixture: the seeded plan passes every rule"
    excluded_dish = env.dish_ids["Ambermoss Sambar"]
    bot.propose_and_confirm(SKIP_WED_LUNCH)

    # While Wed lunch is skipped, its main's only item is excluded by a note (rule 6).
    env.add_exclude_item_note("ambermoss", "2026-12-15")
    dinner_before = env.meal_rows(WED, "dinner")
    others_before = [r for r in env.all_meal_rows() if (r["date"], r["slot"]) != (WED, "lunch")]

    bot.propose_and_confirm(
        raw("unskip_meal", date=WED, slot="lunch"), at=T0 + timedelta(minutes=10)
    )

    live = [r for r in env.meal_rows(WED, "lunch") if r["status"] != "skipped"]
    assert live and live[0]["position"] == 0, (
        "B13: after unskip the slot must hold a planned main again (position 0)"
    )
    assert all(r["dish_id"] != excluded_dish for r in live), (
        "B13: unskip_meal must replan a slot whose dishes now fail a rule"
    )
    with env.connect() as conn:
        for r in live:
            (main_items,) = conn.execute(
                "SELECT main_items FROM dishes WHERE id = ?", (r["dish_id"],)
            ).fetchone()
            assert "ambermoss" not in json.loads(main_items), "B13: replanned dish breaks rule 6"
    assert plan_violations(env) == [], "B13: the replanned slot must pass every hard rule"
    assert env.meal_rows(WED, "dinner") == dinner_before, "B13: dinner unchanged"
    assert [
        r for r in env.all_meal_rows() if (r["date"], r["slot"]) != (WED, "lunch")
    ] == others_before, "B13: the replan may touch only Wed lunch"
