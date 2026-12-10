"""B4 Read actions, slash commands, cap fallback, loop guard (GitHub issue #33, issues.md B4).

Criteria (prd 12, tech-design 16.4, and the B4 row of specs/issues.md):
    B6     model cap reached -> no model call; /today, /week, /list and /spend still answer.
           (With prd 4.2 "the bot says so once": the model-down rule of tech-design 8.5.)
    B4-list   /list returns the fixture's expected text (issue row; no prd ID of its own).
    B4-admin  the admin summary returns the fixture's expected text, to the admin only.
    B4-spend  spend shows both groupings and labelled sources, and "show the Blinkit orders"
              lists purchases and opens one (left by S1, tech-design 4.2).
    G10    the 51st model call in an hour -> no call, commands work, one alert.

Tests for the issue-row criteria that have no prd ID are named `test_B4issue_...`, so they
can't be mistaken for prd 12's B4 (stale Confirm, issue B3).

Interface contract: specs/tech-design.md 8.5 (with 8.2 for `Intent`, 8.1 for the poller, 7.1
for `LLM`, 11.2 for alerts, 4.2 for spend and the shopping list, 4 for the tables). Names used:
`app.bot.replies`: `Reads` (`handlers()`), `plan_reply`, `admin_reply`, `parse_command`,
`SOURCE_LABELS`, `COMMANDS`, `ADMIN_ONLY`, `UNKNOWN_COMMAND`; `app.bot.intent`: `Intent`
(`commands=`), `MODEL_DOWN`, `CAPABILITIES`, `CLARIFY`; `app.bot.poller.Poller`, `load_users`;
`app.bot.telegram.Update`; `app.llm.LLM`; `app.alerts.raise_alert`, `clear_alert`,
`send_pending`; `app.events.record`; `app.clock.frozen`.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Wiring as 8.5 gives it for `app.main`: `Reads(db_path, client, dropped=lambda: poller.dropped)`
  and `Intent(db_path, llm, client, handlers=reads.handlers(), commands=reads)`, with B1's
  `Poller(on_text=intent.on_text)`. Messages go in through the poller, as in production.
- "Cap reached" is tested two ways: no model (`llm` None, no key) and F3's real `LLM` with a
  month cap below one call's estimate, so `call` raises `CapExceeded` before sending.
- Expected texts are files in acceptance/fixtures/b4/expected. Plan replies are compared
  exactly (8.5 fixes the blank line between date blocks); every other reply is compared line by
  line with blank lines ignored, because 8.5 and 4.2 leave those separators open.
- Line prices and the total in `purchase_reply` are taken to have 2 decimals like every other
  rupee amount in 4.2 and 8.5 (`₹40.00`); 8.5 doesn't say. The orders list's last line is the
  literal text `Send /bill <number> to see its lines.` as 8.5 writes it.
- Admin times come from rows written by the real modules under `clock.frozen` (F3 `start_run`
  and `end_run`, F2 `events.record` for heartbeats, A1 `raise_alert`), so the test does not
  depend on their stored time format. `capture_runs` has no writer before C1, so rows are
  inserted as the A5 tests do (ISO 8601 UTC with milliseconds).
- Model spend for the admin line is written by F3's `LLM` with a fake client on runs of kind
  `test` (left out of "Last runs"), using the existing `bot_intent` prompt file.
- "Today" is Tue 15 Dec 2026, 10:00 IST (a message's `sent_at`), inside `clock.frozen`.
- Not checked here (stated in the PR): the `app.main` wiring itself, because the app starts the
  poller only with real bot secrets and a real Telegram client.

Every model and Telegram call goes to a fake that records calls; no network (the H7 plugin would
fail the run). IDs, names, stores and amounts are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "b4"
EXPECTED = FIXTURES / "expected"

# Synthetic allow-list (invented IDs): K is the admin, W is not.
K_USER, K_CHAT = 7_100_000_011, 7_100_000_011
W_USER, W_CHAT = 7_100_000_012, 7_200_000_012
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

SENT_AT = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)  # Tue 15 Dec 2026, 10:00 IST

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

# Tables a read reply or a command must leave as they were (8.5: reads change nothing).
READ_EXEMPT = {"events", "llm_calls", "runs", "bot_messages", "bot_offset", "alerts"}

OUT_PRICE = 10.0 / 1_000_000  # Sonnet 5.5 output price per token (tech-design 7.1)


def ist(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=IST)


def raw(action: Any, **fields: Any) -> dict[str, Any]:
    """A tool input as the strict schema shapes it: every field present, null unless given."""
    out: dict[str, Any] = {"action": action}
    out.update(dict.fromkeys(FIELDS))
    out.update(fields)
    return out


def expected(name: str) -> str:
    return (EXPECTED / f"{name}.txt").read_text(encoding="utf-8")


def lines(text: str) -> list[str]:
    """Non-blank lines with trailing spaces removed."""
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def exact(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


# --------------------------------------------------------------------------- fake model


def usage(input_tokens: int = 900, output_tokens: int = 150) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def tool_use(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id="toolu_fake_1", name="choose_action", input=payload)


def choose(action: str, **fields: Any) -> SimpleNamespace:
    """A model reply that calls choose_action once."""
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[tool_use(raw(action, **fields))],
        stop_reason="tool_use",
        stop_sequence=None,
        usage=usage(),
    )


def plain(output_tokens: int = 150) -> SimpleNamespace:
    """A plain text reply (used for direct `LLM.call`s that only add spend or call counts)."""
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text="ok")],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=usage(input_tokens=0, output_tokens=output_tokens),
    )


class ApiError(Exception):
    """An SDK-like error carrying `status_code` (tech-design 7.1 classifies on it)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class FakeMessages:
    outcomes: list[Any]
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if not self.outcomes:
            raise AssertionError("B4 test: a model call that the test did not plan for")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeModel:
    def __init__(self, outcomes: list[Any] | None = None) -> None:
        self.messages = FakeMessages(list(outcomes or []))


# --------------------------------------------------------------------------- fake Telegram


@dataclass
class FakeTelegram:
    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    def sent(self) -> list[tuple[int, str]]:
        return [args for name, args in self.calls if name == "send_message"]


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    db_path: Path
    intent_mod: Any
    replies_mod: Any
    poller_mod: Any
    telegram_mod: Any
    llm_mod: Any
    clock_mod: Any
    alerts_mod: Any
    events_mod: Any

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
                if name in READ_EXEMPT:
                    continue
                cur = conn.execute(f'SELECT * FROM "{name}"')  # noqa: S608 (names from schema)
                out[name] = sorted(cur.fetchall(), key=repr)
        return out

    def bot_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE type = 'bot_message' ORDER BY rowid"
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            payload = item["payload"]
            item["payload"] = json.loads(payload) if isinstance(payload, str) else payload
            out.append(item)
        return out

    def count(self, table: str, where: str = "1 = 1") -> int:
        with self.connect() as conn:
            sql = f"SELECT COUNT(*) FROM {table} WHERE {where}"  # noqa: S608 (test constants)
            return int(conn.execute(sql).fetchone()[0])

    def alert_rows(self, kind: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM alerts WHERE kind = ? ORDER BY id", (kind,))
            ]


def _load_household(db_path: Path) -> None:
    data = json.loads((FIXTURES / "household.json").read_text(encoding="utf-8"))
    order = [
        "items",
        "dishes",
        "plans",
        "meals",
        "days",
        "pantry_items",
        "usual_haul",
        "notes",
        "purchases",
        "purchase_lines",
    ]
    with sqlite3.connect(db_path) as conn:
        for table in order:
            for row in data[table]:
                cols = list(row)
                values = [json.dumps(v) if isinstance(v, (list, dict)) else v for v in row.values()]
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(cols)})"  # noqa: S608 (fixture keys)
                    f" VALUES ({', '.join('?' for _ in cols)})",
                    values,
                )


def _import(name: str, what: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"B4: cannot import {name} ({what}): {exc!r}")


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
        pytest.fail(f"B4: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    _load_household(db_path)
    return Env(
        db_path,
        _import("app.bot.intent", "B2 intent"),
        _import("app.bot.replies", "B4 read replies and commands, tech-design 8.5"),
        _import("app.bot.poller", "B1 poller"),
        _import("app.bot.telegram", "B1 telegram"),
        _import("app.llm", "F3 llm"),
        _import("app.clock", "F5 clock"),
        _import("app.alerts", "A1 alerts"),
        _import("app.events", "F2 events"),
    )


@dataclass
class Bot:
    env: Env
    model: FakeModel
    llm: Any
    telegram: FakeTelegram
    poller: Any
    next_update: int = 100

    def send(
        self,
        text: str,
        *,
        role: str = "k",
        at: datetime = SENT_AT,
        sent_at: datetime | None = None,
        chat_type: str = "private",
    ) -> list[str]:
        """Deliver one update through the poller at clock time `at`; return the texts sent."""
        user, chat = (K_USER, K_CHAT) if role == "k" else (W_USER, W_CHAT)
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=user,
            chat_id=chat,
            chat_type=chat_type,
            text=text,
            sent_at=sent_at or at,
        )
        self.next_update += 1
        before = len(self.telegram.sent())
        self.telegram.batches.append([update])
        with self.env.clock_mod.frozen(at):
            fetched = asyncio.run(self.poller.poll_once(timeout=0))
        assert fetched == 1
        return [t for _chat, t in self.telegram.sent()[before:]]

    def reply(self, text: str, **kw: Any) -> str:
        """Send and return the one reply (fails if there is not exactly one)."""
        got = self.send(text, **kw)
        assert len(got) == 1, f"B4: expected one reply to {text!r}, got {len(got)}: {got!r}"
        return got[0]

    @property
    def created(self) -> list[dict[str, Any]]:
        return self.model.messages.created


def make_bot(
    env: Env,
    outcomes: list[Any] | None = None,
    *,
    with_llm: bool = True,
    month_cap_usd: float = 14.0,
) -> Bot:
    """Poller -> Intent (with B4's Reads) -> real LLM with a fake model; fake Telegram."""
    model = FakeModel(outcomes)
    llm = env.llm_mod.LLM(env.db_path, model, month_cap_usd=month_cap_usd) if with_llm else None
    telegram = FakeTelegram()
    holder: dict[str, Any] = {}
    reads = env.replies_mod.Reads(env.db_path, telegram, dropped=lambda: holder["poller"].dropped)
    intent = env.intent_mod.Intent(
        env.db_path, llm, telegram, handlers=reads.handlers(), commands=reads
    )
    users = env.poller_mod.load_users(BOT_USERS_RAW)
    poller = env.poller_mod.Poller(env.db_path, telegram, users, on_text=intent.on_text)
    holder["poller"] = poller
    return Bot(env, model, llm, telegram, poller)


def direct_calls(bot: Bot, at: datetime, n: int, run_kind: str = "bot_message") -> None:
    """n model calls through F3's LLM at time `at`, each on its own run of `run_kind`."""
    assert bot.llm is not None
    bot.model.messages.outcomes[0:0] = [plain() for _ in range(n)]
    with bot.env.clock_mod.frozen(at):
        for _ in range(n):
            run_id = bot.llm.start_run(run_kind)
            bot.llm.call(
                purpose="bot_intent",
                run_id=run_id,
                prompt="bot_intent",
                messages=[{"role": "user", "content": "synthetic message"}],
            )


def event_actions(env: Env) -> list[str]:
    return [e["payload"]["action"] for e in env.bot_events()]


def assert_command_event(event: dict[str, Any], action: str, fields_ok: bool = True) -> None:
    p = event["payload"]
    assert p["action"] == action, f"8.5: command event action {p['action']!r}, want {action!r}"
    assert p["model_ok"] is False, "8.5: a command's event has model_ok false"
    assert p["fields_ok"] is fields_ok, f"8.5: fields_ok for {action}"
    assert p["clarify_turn"] == 0
    assert p["cost_usd"] == 0


# =========================================================================== B6


@pytest.mark.parametrize("down", ["no_model", "month_cap"])
def test_B6_cap_reached_no_model_call_and_commands_still_answer(env: Env, down: str) -> None:
    if down == "no_model":
        bot = make_bot(env, with_llm=False)
    else:
        # The month cap is below one call's worst case, so `call` refuses before sending.
        bot = make_bot(env, month_cap_usd=0.001)
    model_down = env.intent_mod.MODEL_DOWN

    assert bot.send("what is for lunch today") == [model_down], "prd 4.2: the bot says so"
    runs_before = env.count("runs")

    assert exact(bot.reply("/today")) == exact(expected("today"))
    assert exact(bot.reply("/week")) == exact(expected("week"))
    assert lines(bot.reply("/list")) == lines(expected("list"))
    assert lines(bot.reply("/spend")) == lines(expected("spend"))

    assert bot.created == [], "B6: no model call is ever sent while the cap is reached"
    assert env.count("llm_calls", "ok = 1") == 0
    assert env.count("runs") == runs_before, "8.5: a command never starts a run"

    events = env.bot_events()
    assert len(events) == 5, "8.2/8.5: one bot_message event per message"
    assert events[0]["payload"]["action"] == "model_unavailable"
    for event, action in zip(
        events[1:], ["show_plan", "show_plan", "show_shopping_list", "show_spend"], strict=True
    ):
        assert_command_event(event, action)


def test_B6_commands_answer_with_no_model(env: Env) -> None:
    """The rest of the 8.5 command table, with no model at all."""
    bot = make_bot(env, with_llm=False)
    replies = env.replies_mod
    capabilities = env.intent_mod.CAPABILITIES
    assert replies.COMMANDS == "Commands: /today /tomorrow /week /list /spend /notes /bill <number>"

    assert exact(bot.reply("/tomorrow")) == exact(expected("tomorrow"))
    assert exact(bot.reply("  /Today@LadleTestBot  ")) == exact(expected("today"))
    assert lines(bot.reply("/notes")) == lines(expected("notes"))
    for number in (1, 2, 5, 8, 11):
        assert lines(bot.reply(f"/bill {number}")) == lines(expected(f"bill_{number}"))
    assert bot.reply("/bill 6").strip() == "No purchase #6.", "8.5: a deleted purchase is not shown"
    assert bot.reply("/bill 99").strip() == "No purchase #99."
    usage_text = "Send /bill and a purchase number, like /bill 12."
    assert bot.reply("/bill").strip() == usage_text
    assert bot.reply("/bill twelve").strip() == usage_text

    admin_help = f"{capabilities}\n\n{replies.COMMANDS} /admin"
    plain_help = f"{capabilities}\n\n{replies.COMMANDS}"
    assert exact(bot.reply("/help")) == exact(admin_help), "8.5: /help adds /admin for the admin"
    assert exact(bot.reply("/start", role="w")) == exact(plain_help)
    assert replies.UNKNOWN_COMMAND == "I don't know that command."
    assert exact(bot.reply("/frobnicate now")) == exact(
        f"{replies.UNKNOWN_COMMAND}\n\n{replies.COMMANDS}"
    )

    assert bot.created == []
    events = env.bot_events()
    want = [
        ("show_plan", True),
        ("show_plan", True),
        ("show_notes", True),
        *[("show_purchase", True)] * 5,
        ("show_purchase", False),
        ("show_purchase", False),
        ("show_purchase", False),
        ("show_purchase", False),
        ("help", True),
        ("help", True),
        ("unknown_command", False),
    ]
    assert len(events) == len(want)
    for event, (action, ok) in zip(events, want, strict=True):
        assert_command_event(event, action, ok)


def test_B6_parse_command(env: Env) -> None:
    parse = env.replies_mod.parse_command
    assert parse("/today") == ("today", "")
    assert parse("  /Today@LadleTestBot  ") == ("today", "")
    assert parse("/spend  Blinkit ") == ("spend", "Blinkit")
    assert parse("/bill 12") == ("bill", "12")
    assert parse("/show_plan x y") == ("show_plan", "x y")
    for text in ("today", "/ today", "hello /today", "/12", "/to-day", "", "   "):
        assert parse(text) is None, f"8.5: {text!r} is not a command"


def test_B6_model_down_said_once_per_role_then_again_after_3_hours(env: Env) -> None:
    bot = make_bot(env, with_llm=False)
    model_down = env.intent_mod.MODEL_DOWN

    assert bot.send("swap lunch", at=SENT_AT) == [model_down]
    assert bot.send("skip friday", at=SENT_AT + timedelta(minutes=5)) == [], (
        "prd 4.2: model down is said once; later messages get no reply"
    )
    # A command answers and resets nothing in the model-down state.
    assert exact(bot.reply("/today", at=SENT_AT + timedelta(minutes=6))) == exact(expected("today"))
    assert bot.send("anything", at=SENT_AT + timedelta(minutes=7)) == []
    # The other role has not been told yet.
    assert bot.send("swap dinner", role="w", at=SENT_AT + timedelta(minutes=8)) == [model_down]
    # 3 hours after K was last told: told again, then quiet again.
    assert bot.send("hello", at=SENT_AT + timedelta(hours=2, minutes=59)) == []
    assert bot.send("hello", at=SENT_AT + timedelta(hours=3)) == [model_down]
    assert bot.send("hello", at=SENT_AT + timedelta(hours=3, minutes=1)) == []

    actions = event_actions(env)
    assert actions == [
        "model_unavailable",
        "model_unavailable",
        "show_plan",
        "model_unavailable",
        "model_unavailable",
        "model_unavailable",
        "model_unavailable",
        "model_unavailable",
    ], "8.5: every message still writes its event, also the silent ones"


def test_B6_model_back_clears_model_down_for_both_roles(env: Env) -> None:
    def err() -> ApiError:
        return ApiError(500, "synthetic server error")

    bot = make_bot(env, [err(), err(), err(), choose("help"), err(), err()])
    intent = env.intent_mod

    assert bot.send("one") == [intent.MODEL_DOWN]
    assert bot.send("one", role="w") == [intent.MODEL_DOWN]
    assert bot.send("two") == [], "8.5: said once per role"
    assert bot.send("what can you do", role="w") == [intent.CAPABILITIES], "the model is back"
    assert bot.send("three") == [intent.MODEL_DOWN], "8.5: a reply clears the state for both"
    assert bot.send("three", role="w") == [intent.MODEL_DOWN]
    assert len(bot.created) == 6
    assert event_actions(env) == [
        "model_error",
        "model_error",
        "model_error",
        "help",
        "model_error",
        "model_error",
    ]


def test_B6_command_drops_a_pending_clarify_question(env: Env) -> None:
    bot = make_bot(env, [choose("cancel_all_meals"), choose("help")])
    assert bot.send("do the thing") == [env.intent_mod.CLARIFY]
    assert exact(bot.reply("/today")) == exact(expected("today"))
    bot.send("what can you do")
    assert len(bot.created) == 2, "8.5: the command made no model call"
    second = json.dumps(bot.created[1].get("messages"), ensure_ascii=False)
    assert "earlier_turns" not in second, "8.5: a command drops the pending clarify question"


def test_B6_late_command_reads_from_the_day_it_was_sent(env: Env) -> None:
    bot = make_bot(env, with_llm=False)
    sent = ist(2026, 12, 14, 23, 30)  # Mon 14 Dec, read on Tue 15 Dec 10:00 IST
    assert exact(bot.reply("/today", at=SENT_AT, sent_at=sent)) == exact(expected("monday"))


def test_B6_reads_and_commands_change_nothing(env: Env) -> None:
    outcomes = [
        choose("show_plan", from_date="2026-12-15", to_date="2026-12-21"),
        choose("show_shopping_list"),
        choose("show_notes"),
        choose("show_spend", month="2026-12", group_by="category"),
        choose("admin_summary"),
    ]
    bot = make_bot(env, outcomes)
    before = env.snapshot()
    for text in ("/today", "/week", "/list", "/spend", "/notes", "/bill 1", "/admin", "/help"):
        bot.send(text)
    for text in ("plan", "list", "notes", "spend", "admin"):
        bot.send(text)
    assert env.snapshot() == before, "8.5: read replies and commands change nothing"


# =========================================================================== B4 issue row


def test_B4issue_list_returns_the_fixture_text(env: Env) -> None:
    bot = make_bot(env, [choose("show_shopping_list")])
    assert lines(bot.reply("/list")) == lines(expected("list"))
    assert lines(bot.reply("what do we need to buy", role="w")) == lines(expected("list"))
    assert event_actions(env) == ["show_shopping_list", "show_shopping_list"]


def test_B4issue_plan_and_notes_by_model(env: Env) -> None:
    bot = make_bot(
        env,
        [
            choose("show_plan", from_date="2026-12-15", to_date="2026-12-21"),
            choose("show_plan", from_date="2026-12-16", to_date="2026-12-16"),
            choose("show_notes"),
        ],
    )
    assert exact(bot.reply("what's on this week")) == exact(expected("week"))
    assert exact(bot.reply("and tomorrow?")) == exact(expected("tomorrow"))
    assert lines(bot.reply("any notes?")) == lines(expected("notes"))


def _seed_admin(env: Env, bot: Bot) -> None:
    """Spend, job runs, heartbeats, capture runs and alerts for the admin fixture text."""
    llm, clock = bot.llm, env.clock_mod
    assert llm is not None

    # Model spend on `test` runs: $5.00 last month; this IST month $1.87, of which today $0.17.
    spend = [
        (ist(2026, 11, 28, 12, 0), 5.00),
        (ist(2026, 12, 3, 10, 0), 1.30),
        (ist(2026, 12, 14, 23, 0), 0.40),  # 17:30 UTC on 14 Dec: yesterday in IST
        (ist(2026, 12, 15, 0, 30), 0.05),  # 19:00 UTC on 14 Dec: today in IST
        (ist(2026, 12, 15, 9, 0), 0.12),
    ]
    for when, usd in spend:
        # In front of any replies the test queued for later messages, so this call takes it.
        bot.model.messages.outcomes.insert(0, plain(output_tokens=round(usd / OUT_PRICE)))
        with clock.frozen(when):
            run_id = llm.start_run("test", cap_usd=50.0)
            llm.call(
                purpose="extraction",
                run_id=run_id,
                prompt="bot_intent",
                messages=[{"role": "user", "content": "synthetic"}],
            )

    # Job runs: the newest per kind is shown; bot_message, eval and test runs are left out.
    def run(kind: str, start: datetime, outcome: str | None, cap: float | None = None) -> None:
        with clock.frozen(start):
            run_id = llm.start_run(kind) if cap is None else llm.start_run(kind, cap_usd=cap)
        if outcome is not None:
            with clock.frozen(start + timedelta(minutes=2)):
                llm.end_run(run_id, outcome)

    run("week_plan", ist(2026, 12, 6, 21, 0), "error")
    run("week_plan", ist(2026, 12, 13, 21, 0), "ok")
    run("daily_check", ist(2026, 12, 14, 23, 0), "error")
    run("intake", ist(2026, 12, 12, 9, 0), "ok")
    run("intake", ist(2026, 12, 15, 9, 12), None)
    run("bot_message", ist(2026, 12, 15, 9, 40), "ok")
    run("eval", ist(2026, 12, 15, 9, 41), "ok", cap=1.0)

    # Kitchen heartbeats.
    for when in (ist(2026, 12, 14, 20, 0), ist(2026, 12, 15, 9, 45)):
        raw_event = {
            "event_id": str(uuid.uuid4()),
            "type": "heartbeat",
            "device_role": "kitchen",
            "app_version": "0.0.0-test",
            "device_ts": when.isoformat(),
            "device_id": "kitchen-test-1",
            "payload": {"cache_age_s": 60, "online": True},
        }
        with clock.frozen(when), env.connect() as conn:
            env.events_mod.record(conn, raw_event)

    # Capture runs (no writer before C1; the A5 tests' format).
    capture = [
        ("blinkit-a", ist(2026, 12, 6, 10, 0), "ok", 3, 3),
        ("blinkit-a", ist(2026, 12, 13, 10, 0), "ok", 5, 4),
        ("instamart-b", ist(2026, 12, 13, 11, 30), "login_needed", 0, 0),
    ]
    with env.connect() as conn:
        for label, when, outcome, seen, saved in capture:
            conn.execute(
                "INSERT INTO capture_runs (account_label, started_at, steps, orders_seen,"
                " orders_saved, cost_usd, outcome, screenshots_path)"
                " VALUES (?, ?, 5, ?, ?, 0.1, ?, NULL)",
                (
                    label,
                    when.astimezone(UTC).isoformat(timespec="milliseconds"),
                    seen,
                    saved,
                    outcome,
                ),
            )

    # Alerts: two open (oldest first), one raised and cleared.
    alerts = env.alerts_mod
    steps = [
        (ist(2026, 12, 14, 12, 0), "raise", "kitchen_offline", "Kitchen screen offline"),
        (ist(2026, 12, 14, 12, 30), "raise", "cost_50", "Model spend over half the cap"),
        (ist(2026, 12, 14, 13, 0), "raise", "capture_gap:blinkit-a", "Capture gap: blinkit-a"),
        (ist(2026, 12, 14, 13, 30), "clear", "cost_50", ""),
    ]
    for when, op, kind, message in steps:
        with clock.frozen(when), env.connect() as conn:
            if op == "raise":
                alerts.raise_alert(conn, kind, message)
            else:
                alerts.clear_alert(conn, kind)
            conn.commit()


def test_B4issue_admin_summary_returns_the_fixture_text(env: Env) -> None:
    bot = make_bot(env, [choose("admin_summary"), choose("admin_summary")])
    _seed_admin(env, bot)
    admin_only = env.replies_mod.ADMIN_ONLY
    assert admin_only == "Only the admin can see that."

    # One ignored update (a group chat) so the restart count shows 1.
    bot.send("hello", role="w", chat_type="group")
    assert bot.poller.dropped == 1

    assert lines(bot.reply("/admin")) == lines(expected("admin")), "8.5 /admin reply"
    assert lines(bot.reply("how's Ladle doing?")) == lines(expected("admin")), (
        "8.5: admin_summary by words gives the same reply"
    )
    assert bot.reply("/admin", role="w").strip() == admin_only, "section 9: admin only"
    assert bot.reply("how's Ladle doing?", role="w").strip() == admin_only

    events = env.bot_events()
    assert [e["payload"]["action"] for e in events] == ["admin_summary"] * 4
    assert [e["payload"]["user_role"] for e in events] == ["k", "k", "w", "w"]


def test_B4issue_admin_reply_with_nothing_yet(env: Env) -> None:
    with env.clock_mod.frozen(SENT_AT), env.connect() as conn:
        text = env.replies_mod.admin_reply(conn, None)
    assert lines(text) == lines(expected("admin_empty")), (
        "8.5: empty states, and no ignored-messages line when dropped is not given"
    )


def test_B4issue_spend_shows_both_groupings_and_labelled_sources(env: Env) -> None:
    assert env.replies_mod.SOURCE_LABELS == {
        "photo": "veg bill",
        "note": "notes",
        "blinkit": "Blinkit",
        "instamart": "Instamart",
    }
    bot = make_bot(
        env,
        [
            choose("show_spend", month="2026-12", group_by="store"),
            choose("show_spend", month="2026-12", group_by="category"),
            choose("show_spend", month="2026-11", group_by="category"),
        ],
    )
    assert lines(bot.reply("spend by store?")) == lines(expected("spend_by_store")), (
        "prd 4.4: this and last month, both groupings, the asked one first, labelled sources"
    )
    assert lines(bot.reply("how much this month?")) == lines(expected("spend"))
    last_month = lines(expected("spend"))
    last_month = last_month[last_month.index("Spend Nov 2026 by category") :]
    assert lines(bot.reply("and in November?")) == last_month, (
        "8.5: a month other than this month shows only that month"
    )
    assert lines(bot.reply("/spend")) == lines(expected("spend"))
    assert event_actions(env) == ["show_spend"] * 4


def test_B4issue_blinkit_orders_are_listed_and_one_opens(env: Env) -> None:
    bot = make_bot(
        env,
        [
            choose("show_spend", month="2026-12", group_by="category", source="Blinkit"),
            choose("show_spend", month="2026-12", group_by="category", source="BLINKIT"),
        ],
    )
    assert lines(bot.reply("show the Blinkit orders")) == lines(expected("spend_blinkit"))
    assert lines(bot.reply("blinkit spend")) == lines(expected("spend_blinkit")), (
        "8.5: a source is matched case-insensitively"
    )
    assert lines(bot.reply("/spend blinkit")) == lines(expected("spend_blinkit"))
    assert lines(bot.reply("/spend Veg Bill")) == lines(expected("spend_veg_bill")), (
        "8.5: a source is matched by its label too"
    )
    assert lines(bot.reply("/spend Amazon")) == lines(expected("spend_unknown_source")), (
        "8.5: an unknown source is used lower-cased, shows No bills yet and no orders list"
    )
    # A purchase number from the list opens its lines.
    assert lines(bot.reply("/bill 2")) == lines(expected("bill_2"))


# =========================================================================== G10


def _assert_one_loop_alert_sent(env: Env) -> None:
    rows = env.alert_rows("bot_loop")
    assert len(rows) == 1 and rows[0]["cleared_at"] is None, (
        "G10: one open bot_loop alert however many messages are refused"
    )
    client = FakeTelegram()
    users = env.poller_mod.load_users(BOT_USERS_RAW)
    with env.clock_mod.frozen(SENT_AT + timedelta(minutes=10)):
        sent = asyncio.run(env.alerts_mod.send_pending(env.db_path, client, users))
    assert sent == 1 and [chat for chat, _ in client.sent()] == [K_CHAT], (
        "G10: one alert, to the admin (ops alert, 11.2)"
    )
    assert client.sent()[0][1].startswith("Alert: ")


def test_G10_51st_bot_call_in_an_hour_is_not_made_commands_work_one_alert(env: Env) -> None:
    bot = make_bot(env, [choose("help")])
    intent = env.intent_mod
    direct_calls(bot, SENT_AT - timedelta(minutes=30), 49)
    assert len(bot.created) == 49

    # The 50th call in the hour is made.
    assert bot.send("what can you do") == [intent.CAPABILITIES]
    assert len(bot.created) == 50
    runs_before = env.count("runs")

    # The 51st is not: no run, no call, model-down once, one alert.
    assert bot.send("skip friday", at=SENT_AT + timedelta(minutes=1)) == [intent.MODEL_DOWN]
    assert bot.send("skip friday", at=SENT_AT + timedelta(minutes=2)) == [], "said once"
    assert bot.send("swap lunch", role="w", at=SENT_AT + timedelta(minutes=3)) == [
        intent.MODEL_DOWN
    ]
    assert len(bot.created) == 50, "G10: the 51st model call in an hour is never made"
    assert env.count("runs") == runs_before, "8.5: the guard starts no run"

    # Commands keep working past the guard.
    assert lines(bot.reply("/list", at=SENT_AT + timedelta(minutes=4))) == lines(expected("list"))
    assert exact(bot.reply("/today", at=SENT_AT + timedelta(minutes=5))) == exact(expected("today"))
    assert len(bot.created) == 50

    events = env.bot_events()
    guarded = [e["payload"] for e in events if e["payload"]["action"] == "loop_guard"]
    assert len(guarded) == 3, "8.5: event action loop_guard for each refused message"
    for p in guarded:
        assert p["model_ok"] is False and p["cost_usd"] == 0

    _assert_one_loop_alert_sent(env)


def test_G10_calls_older_than_an_hour_do_not_count(env: Env) -> None:
    bot = make_bot(env, [choose("help")])
    direct_calls(bot, SENT_AT - timedelta(minutes=61), 50)
    assert bot.send("what can you do") == [env.intent_mod.CAPABILITIES]
    assert len(bot.created) == 51
    assert env.alert_rows("bot_loop") == []


def test_G10_calls_from_other_runs_do_not_count(env: Env) -> None:
    bot = make_bot(env, [choose("help")])
    bot.model.messages.outcomes[0:0] = [plain() for _ in range(50)]
    with env.clock_mod.frozen(SENT_AT - timedelta(minutes=10)):
        for _ in range(50):
            run_id = bot.llm.start_run("test", cap_usd=5.0)
            bot.llm.call(
                purpose="bot_intent",
                run_id=run_id,
                prompt="bot_intent",
                messages=[{"role": "user", "content": "synthetic"}],
            )
    assert bot.send("what can you do") == [env.intent_mod.CAPABILITIES], (
        "11.2: only calls on bot_message runs count toward the loop guard"
    )


def test_G10_spend_limit_error_model_down_once_commands_work_one_alert(env: Env) -> None:
    def limit() -> ApiError:
        return ApiError(400, "Your credit balance is too low (synthetic spend limit)")

    bot = make_bot(env, [limit(), limit()])
    model_down = env.intent_mod.MODEL_DOWN
    assert bot.send("swap lunch") == [model_down]
    assert bot.send("swap dinner", at=SENT_AT + timedelta(minutes=1)) == [], "said once"
    assert lines(bot.reply("/list", at=SENT_AT + timedelta(minutes=2))) == lines(expected("list"))
    assert event_actions(env) == ["model_unavailable", "model_unavailable", "show_shopping_list"]
    rows = env.alert_rows("spend_limit")
    assert len(rows) == 1 and rows[0]["cleared_at"] is None, "G10: one spend-limit alert"
