"""B6 Told-cook 8 PM question (GitHub issue #37, specs/issues.md B6).

Criteria (prd 12, tech-design 16.4):
    W7   Integration: told-the-cook answer can be given for any of the last 7 cook days and
         changed; v_followed_days uses the latest; an unanswered counted day is not followed;
         a skip day is not counted.
    B2   (extended to typed told_cook) a mocked model result produces a proposal and no change;
         Confirm applies it once (a second tap does nothing); Cancel, a tap after expires_at,
         and a tap from the other user or another chat don't.

Interface contract: specs/tech-design.md 8.7 (with 8.4 for `Proposals`, 8.2 for `Intent` and the
date window, 8.1 for the poller and the Telegram client, 5.1 for `v_followed_days`, 6.1 for the
clock, prd 8.1 for the events). These tests use only the names it lists:
`app.bot.told_cook`: `ToldCook` (`ask_due`, `on_callback`, `route`, `run_loop`), `SPEC`, `due`,
`question_text`, `answer_phrase`, `QUESTION_TIME`, `ASK_UNTIL`, `RUN_KIND`, `CHECK_EVERY_S`,
`YES_LABEL`, `NO_LABEL`, `TOO_OLD`, `ALREADY_ANSWERED`; plus `app.bot.proposals` (`Proposals`,
`LIFETIME`, `long_day`, `EXPIRED_TAP`, `OUT_OF_WINDOW`), `app.bot.intent.Intent`, `app.llm.LLM`,
`app.bot.poller.Poller` / `load_users`, `app.bot.telegram.Update`, `app.clock.frozen`,
`app.events.record`, and the `days`, `runs`, `proposals` and `events` tables and the
`v_followed_days` / `v_followed_share_weekly` views.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Wiring as 8.7 "Running it" gives it for `app.main`: `ToldCook(db_path, client, users)`,
  `SPEC` registered on `Proposals` with `Proposals.register(SPEC)` (8.4 names `register`; skipped
  when `handlers()` already holds `told_cook`), `Intent(handlers=proposals.handlers())`, and
  `Poller(on_text=intent.on_text, on_callback=told.route(proposals.on_callback))`. Every message
  and tap goes in through the poller; the model is F3's `LLM` with a fake SDK client; Telegram is
  a fake recording `send_message`, `send_buttons`, `edit_message` and `answer_callback`.
- `ask_due` and `on_callback` are awaited; `LIFETIME` may be a `timedelta` or seconds;
  `QUESTION_TIME` / `ASK_UNTIL` are compared as `datetime.time`.
- "No change" is: every table other than `events`, `llm_calls`, `runs`, `bot_messages`,
  `bot_offset` and `proposals` is the same, and no `told_cook_answered` event was written.
- Setup writes a skipped day straight into `days` plus its `day_skipped` event through
  `app.events.record` (what B3's skip_day apply writes, 8.4), so the skip is in the views.
- Today is Fri 18 Dec 2026 IST unless a test says otherwise. Window start (7th cook day before
  today) is Thu 10 Dec; Sun 13 and Sun 20 Dec are Sundays; Sat 19 Dec is after today.
- Not checked (stated in the PR): `run_loop`'s real 5-minute timing and `app.main` starting it
  beside the poller (needs the bot secrets and a real Telegram client); the loop is checked by
  running it with a short `every_s` on the fake clock.

Every model and Telegram call goes to a fake; no network (the H7 plugin would fail the run).
Dish names, IDs and texts are synthetic; Telegram IDs are small invented numbers.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import time as _time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
REPO_ROOT = Path(__file__).resolve().parent.parent
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
CATALOG = Path(__file__).resolve().parent / "fixtures" / "b6" / "catalog.json"

IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (invented small IDs; never real ones).
K_USER, K_CHAT = 6101, 7101
W_USER, W_CHAT = 6102, 7202
CHAT_OF = {"k": K_CHAT, "w": W_CHAT}
USER_OF = {"k": K_USER, "w": W_USER}


def users_raw(k_told: bool = True, w_told: bool = True) -> str:
    return json.dumps(
        [
            {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": k_told},
            {
                "user_id": W_USER,
                "chat_id": W_CHAT,
                "role": "w",
                "admin": False,
                "told_cook": w_told,
            },
        ]
    )


def ist(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=IST)


TODAY = date(2026, 12, 18)  # Friday
EVENING = ist(18, 20, 0)  # Fri 18 Dec, 20:00 IST
WINDOW = [
    "2026-12-10",
    "2026-12-11",
    "2026-12-12",
    "2026-12-14",
    "2026-12-15",
    "2026-12-16",
    "2026-12-17",
    "2026-12-18",
]  # window start (7th cook day before today) to today, Sundays left out
OUTSIDE = {
    "too_old": "2026-12-09",
    "sunday": "2026-12-13",
    "after_today": "2026-12-19",
    "next_sunday": "2026-12-20",
}

TOO_OLD_TEXT = "That day is too far back to answer."
ALREADY_TEXT = (
    'That day already has an answer. To change it, tell me, like "the cook was told today".'
)
PHRASE = {
    "yes": "someone told the cook what to cook",
    "no": "nobody told the cook what to cook",
}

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


def raw(action: str, **fields: Any) -> dict[str, Any]:
    """A tool input as the strict schema shapes it: every field present, "" or 0 unless given."""
    out: dict[str, Any] = {"action": action}
    for name in FIELDS:
        out[name] = 0 if name in NUMERIC else ""
    out.update(fields)
    return out


def told(day: str, answer: str) -> dict[str, Any]:
    return raw("told_cook", date=day, answer=answer)


def as_td(value: Any) -> timedelta:
    return value if isinstance(value, timedelta) else timedelta(seconds=float(value))


# --------------------------------------------------------------------------- fake model


def _usage() -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=900,
        output_tokens=150,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def _reply(payload: dict[str, Any]) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", id="toolu_fake_1", name="choose_action", input=payload)
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[block],
        stop_reason="tool_use",
        stop_sequence=None,
        usage=_usage(),
    )


@dataclass
class FakeMessages:
    outcomes: list[Any] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if not self.outcomes:
            raise AssertionError("W7 test: more model calls than planned (one per message)")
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
    fail_chats: set[int] = field(default_factory=set)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        if chat_id in self.fail_chats:
            raise ConnectionError("fake Telegram: send failed")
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


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    db_path: Path
    told_mod: Any
    proposals_mod: Any
    intent_mod: Any
    poller_mod: Any
    telegram_mod: Any
    llm_mod: Any
    clock_mod: Any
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

    def answers(self) -> list[dict[str, Any]]:
        return [e["payload"] for e in self.events("told_cook_answered")]

    def told_cook(self, day: str) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT told_cook FROM days WHERE date = ?", (day,)).fetchone()
        return None if row is None else row[0]

    def runs(self, kind: str = "told_cook_question") -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM runs WHERE kind = ? ORDER BY id", (kind,))
            ]

    def proposals(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM proposals ORDER BY created_at")]

    def proposal(self, pid: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
        assert row is not None, f"no proposals row {pid!r}"
        return dict(row)

    def record(self, etype: str, payload: dict[str, Any], at: datetime) -> None:
        raw_event = {
            "event_id": str(uuid.uuid4()),
            "type": etype,
            "device_role": "household",
            "app_version": "0.0.0-test",
            "device_ts": at.isoformat(),
            "payload": payload,
        }
        with self.clock_mod.frozen(at), sqlite3.connect(self.db_path) as conn:
            assert self.events_mod.record(conn, raw_event) is True

    def skip_day(self, day: str, at: datetime) -> None:
        """Setup: what B3's skip_day apply writes (8.4): skipped in `days` and the views."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO days (date, skipped_reason) VALUES (?, 'away') "
                "ON CONFLICT DO UPDATE SET skipped_reason = 'away'",
                (day,),
            )
        self.record("day_skipped", {"date": day, "reason": "skip"}, at)

    def set_answer(self, day: str, answer: str) -> None:
        """Setup only: a stored answer in `days` (for example typed earlier)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO days (date, told_cook) VALUES (?, ?) "
                "ON CONFLICT DO UPDATE SET told_cook = excluded.told_cook",
                (day, answer),
            )

    def followed(self) -> dict[str, tuple[int, Any, int]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT date, counted, answer, followed FROM v_followed_days ORDER BY date"
            ).fetchall()
        return {r["date"]: (r["counted"], r["answer"], r["followed"]) for r in rows}


def _import(name: str, what: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"B6: {name} does not exist yet ({what}): {exc!r}")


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
        pytest.fail(f"B6: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env={**os.environ, DB_ENV: str(db_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"B6 setup: catalog import failed: {result.stderr[-500:]}"
    told_mod = _import("app.bot.told_cook", "tech-design 8.7")
    return Env(
        db_path,
        told_mod,
        _import("app.bot.proposals", "B3, tech-design 8.4"),
        _import("app.bot.intent", "B2, tech-design 8.2"),
        _import("app.bot.poller", "B1, tech-design 8.1"),
        _import("app.bot.telegram", "B1, tech-design 8.1"),
        _import("app.llm", "F3, tech-design 7.1"),
        _import("app.clock", "F5, tech-design 6.1"),
        _import("app.events", "F2, tech-design 5"),
    )


def T(env: Env, name: str) -> Any:
    assert hasattr(env.told_mod, name), f"8.7: app.bot.told_cook.{name} is missing"
    return getattr(env.told_mod, name)


def P(env: Env, name: str) -> Any:
    return getattr(env.proposals_mod, name)


@dataclass
class Bot:
    env: Env
    model: FakeModel
    telegram: FakeTelegram
    users: dict[int, Any]
    told: Any
    proposals: Any
    poller: Any
    next_update: int = 300

    def _poll(self, update: Any, at: datetime) -> None:
        self.telegram.batches.append([update])
        with self.env.clock_mod.frozen(at):
            fetched = asyncio.run(self.poller.poll_once(timeout=0))
        assert fetched == 1

    def ask(self, at: datetime) -> int:
        async def go() -> int:
            return int(await self.told.ask_due())

        with self.env.clock_mod.frozen(at):
            return asyncio.run(go())

    def tap(self, data: str, *, role: str, at: datetime, chat_id: int | None = None) -> None:
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role] if chat_id is None else chat_id,
            chat_type="private",
            text=None,
            sent_at=at.astimezone(UTC),
            callback_id=f"cbq-b6-{self.next_update}",
            callback_data=data,
        )
        self.next_update += 1
        self._poll(update, at)

    def say(self, payload: dict[str, Any], *, role: str, at: datetime) -> None:
        """One household message; the fake model answers with this choose_action input."""
        self.model.messages.outcomes.append(_reply(payload))
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=USER_OF[role],
            chat_id=CHAT_OF[role],
            chat_type="private",
            text="about what the cook made",
            sent_at=at.astimezone(UTC),
        )
        self.next_update += 1
        self._poll(update, at)

    def questions(self, mark: int = 0) -> list[tuple[int, str, list[tuple[str, str]], int]]:
        out = []
        for chat, text, buttons, mid in self.telegram.since(mark, "send_buttons"):
            labels = [tuple(b) for b in buttons]
            if labels and labels[0][1].startswith("t:"):
                out.append((chat, text, labels, mid))
        return out

    def last_proposal(self) -> tuple[int, str, str, int]:
        sends = [
            s
            for s in self.telegram.since(0, "send_buttons")
            if s[2] and s[2][0][1].startswith("c:")
        ]
        assert sends, "no proposal message (Confirm/Cancel buttons) was sent"
        chat, text, buttons, mid = sends[-1]
        return chat, text, buttons[0][1][2:], mid


def make_bot(env: Env, *, k_told: bool = True, w_told: bool = True) -> Bot:
    model = FakeModel()
    llm = env.llm_mod.LLM(env.db_path, model, month_cap_usd=14.0)
    telegram = FakeTelegram()
    users = env.poller_mod.load_users(users_raw(k_told, w_told))
    told_cook = T(env, "ToldCook")(env.db_path, telegram, users)
    proposals = env.proposals_mod.Proposals(env.db_path, telegram, users)
    if "told_cook" not in proposals.handlers():
        assert hasattr(proposals, "register"), "8.4: Proposals.register adds an action's spec"
        proposals.register(T(env, "SPEC"))
    intent = env.intent_mod.Intent(env.db_path, llm, telegram, handlers=proposals.handlers())
    poller = env.poller_mod.Poller(
        env.db_path,
        telegram,
        users,
        on_text=intent.on_text,
        on_callback=told_cook.route(proposals.on_callback),
    )
    return Bot(env, model, telegram, users, told_cook, proposals, poller)


def buttons_for(day: str) -> list[tuple[str, str]]:
    return [("Yes", f"t:{day}:yes"), ("No", f"t:{day}:no")]


# =========================================================================== W7: names and timing


def test_W7_names_and_texts(env: Env) -> None:
    assert T(env, "QUESTION_TIME") == time(20, 0)
    assert T(env, "ASK_UNTIL") == time(22, 0)
    assert T(env, "RUN_KIND") == "told_cook_question"
    assert T(env, "CHECK_EVERY_S") == 300
    assert T(env, "YES_LABEL") == "Yes" and T(env, "NO_LABEL") == "No"
    assert T(env, "TOO_OLD") == TOO_OLD_TEXT
    assert T(env, "ALREADY_ANSWERED") == ALREADY_TEXT
    assert T(env, "question_text")(date(2026, 12, 18)) == (
        "Did anyone tell the cook what to cook today, Friday 18 Dec?"
    )
    assert T(env, "answer_phrase")("yes") == PHRASE["yes"]
    assert T(env, "answer_phrase")("no") == PHRASE["no"]
    spec = T(env, "SPEC")
    assert spec.action == "told_cook" and spec.kind == "none", "8.7: kind `none`, no version"


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (ist(14, 19, 59), None),
        (ist(14, 20, 0), date(2026, 12, 14)),
        (ist(19, 21, 59), date(2026, 12, 19)),  # Saturday is a cook day
        (ist(14, 22, 0), None),
        (ist(14, 9, 0), None),
        (ist(13, 20, 30), None),  # Sunday
        (ist(20, 20, 30), None),  # Sunday
    ],
)
def test_W7_due_mon_to_sat_from_2000_until_2200_ist(
    env: Env, at: datetime, expected: date | None
) -> None:
    assert T(env, "due")(at) == expected
    assert T(env, "due")(at.astimezone(UTC)) == expected, "8.7: the IST date and time of `now`"


# =========================================================================== W7: the 8 PM question


def test_W7_question_sent_to_both_with_buttons_runs_row_and_bot_push(env: Env) -> None:
    bot = make_bot(env)
    before = env.snapshot()
    sent = bot.ask(ist(14, 20, 0))

    assert sent == 2, "8.7: the question goes to both (decisions.md 7 Dec)"
    qs = bot.questions()
    assert [q[0] for q in qs] == [K_CHAT, W_CHAT], "8.7: one question per user, ordered by role"
    for _chat, text, buttons, _mid in qs:
        assert text == "Did anyone tell the cook what to cook today, Monday 14 Dec?"
        assert buttons == buttons_for("2026-12-14")
    assert bot.telegram.since(0, "send_message") == []

    runs = env.runs()
    assert len(runs) == 1, "8.7: one runs row per sending"
    run = runs[0]
    assert run["outcome"] == "sent"
    assert float(run["cap_usd"]) == 0 and float(run["spent_usd"]) == 0
    with env.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 0, "no model call"

    pushes = env.events("bot_push")
    assert len(pushes) == 2
    assert [e["payload"]["user_role"] for e in pushes] == ["k", "w"]
    for e in pushes:
        p = e["payload"]
        assert p["kind"] == "told_cook_question" and p["delivered"] is True
        assert p["job_run_id"] == run["id"]
        assert e["device_role"] == "system"
    assert env.answers() == [] and env.snapshot() == before, "asking changes no day"


def test_W7_question_once_per_date_then_again_next_evening(env: Env) -> None:
    bot = make_bot(env)
    assert bot.ask(ist(14, 20, 0)) == 2
    mark = bot.telegram.mark()
    assert bot.ask(ist(14, 20, 5)) == 0
    assert bot.ask(ist(14, 21, 55)) == 0
    assert bot.telegram.outgoing_since(mark) == [], "8.7: sent already, once per date"
    assert len(env.runs()) == 1 and len(env.events("bot_push")) == 2

    assert bot.ask(ist(15, 20, 0)) == 2, "the next cook day gets its own question"
    assert [q[1] for q in bot.questions(mark)] == [
        "Did anyone tell the cook what to cook today, Tuesday 15 Dec?"
    ] * 2
    assert len(env.runs()) == 2


@pytest.mark.parametrize(
    "at",
    [ist(14, 19, 55), ist(14, 22, 0), ist(14, 23, 30), ist(15, 7, 0), ist(13, 20, 0)],
    ids=["before_2000", "at_2200", "late_night", "next_morning", "sunday"],
)
def test_W7_question_not_sent_outside_window(env: Env, at: datetime) -> None:
    bot = make_bot(env)
    assert bot.ask(at) == 0
    assert bot.telegram.outgoing_since(0) == []
    assert env.runs() == [] and env.events("bot_push") == []


def test_W7_question_not_sent_on_a_skip_day(env: Env) -> None:
    bot = make_bot(env)
    env.skip_day("2026-12-16", ist(15, 11, 0))
    assert bot.ask(ist(16, 20, 0)) == 0, "8.7/W7: a skip day isn't counted, so no question"
    assert bot.telegram.outgoing_since(0) == []
    assert env.runs() == [] and env.events("bot_push") == []


def test_W7_question_not_sent_when_the_day_already_has_an_answer(env: Env) -> None:
    bot = make_bot(env)
    env.set_answer("2026-12-17", "no")
    assert bot.ask(ist(17, 20, 0)) == 0
    assert bot.telegram.outgoing_since(0) == []
    assert env.runs() == []


def test_W7_question_only_to_users_with_told_cook_true(env: Env) -> None:
    bot = make_bot(env, k_told=False, w_told=True)
    assert bot.ask(ist(14, 20, 0)) == 1
    assert [q[0] for q in bot.questions()] == [W_CHAT]
    assert [e["payload"]["user_role"] for e in env.events("bot_push")] == ["w"]


def test_W7_question_with_no_told_cook_user_writes_nothing(env: Env) -> None:
    bot = make_bot(env, k_told=False, w_told=False)
    assert bot.ask(ist(14, 20, 0)) == 0
    assert bot.telegram.outgoing_since(0) == []
    assert env.runs() == [] and env.events("bot_push") == []


def test_W7_question_every_send_failed_writes_nothing_and_retries(env: Env) -> None:
    bot = make_bot(env)
    bot.telegram.fail_chats = {K_CHAT, W_CHAT}
    assert bot.ask(ist(14, 20, 0)) == 0
    assert env.runs() == [] and env.events("bot_push") == []

    bot.telegram.fail_chats = set()
    assert bot.ask(ist(14, 20, 5)) == 2, "8.7: tried again on the next check while still due"
    assert len(env.runs()) == 1 and len(env.events("bot_push")) == 2


def test_W7_question_one_send_failed_counts_the_one_that_worked(env: Env) -> None:
    bot = make_bot(env)
    bot.telegram.fail_chats = {K_CHAT}
    assert bot.ask(ist(14, 20, 0)) == 1
    assert len(env.runs()) == 1
    pushes = env.events("bot_push")
    assert {e["payload"]["user_role"] for e in pushes if e["payload"]["delivered"]} == {"w"}
    bot.telegram.fail_chats = set()
    assert bot.ask(ist(14, 20, 5)) == 0, "8.7: one send worked, so the date is done"


def test_W7_run_loop_asks_on_the_check_and_stops(env: Env) -> None:
    bot = make_bot(env)
    assert inspect.iscoroutinefunction(bot.told.run_loop)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(bot.told.run_loop(stop, every_s=0.01))
        deadline = _time.monotonic() + 5
        while len(bot.questions()) < 2 and _time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=5)

    with env.clock_mod.frozen(ist(14, 20, 0)):
        asyncio.run(go())
    assert len(bot.questions()) == 2, "8.7: the loop calls ask_due, which sends once per date"
    assert len(env.runs()) == 1


# =========================================================================== W7: button answers


def test_W7_first_tap_saves_the_answer_and_edits_both_copies(env: Env) -> None:
    bot = make_bot(env)
    bot.ask(ist(14, 20, 0))
    (k_chat, _t, _b, k_mid), (w_chat, _t2, _b2, w_mid) = bot.questions()
    before_pushes = len(env.events("bot_push"))

    mark = bot.telegram.mark()
    bot.tap("t:2026-12-14:no", role="w", at=ist(14, 20, 10))

    assert env.told_cook("2026-12-14") == "no"
    evs = env.events("told_cook_answered")
    assert [e["payload"] for e in evs] == [
        {"date": "2026-12-14", "answer": "no", "previous_answer": None, "via": "button"}
    ]
    assert evs[0]["device_role"] == "household"
    edits = bot.telegram.since(mark, "edit_message")
    assert (W_CHAT, w_mid, "Answered: No.") in edits, "8.7: the tapper's copy shows the answer"
    assert (K_CHAT, k_mid, "Answered: No (in the other chat).") in edits, (
        "8.7: the other copy is edited, no names (decisions.md 10 Dec)"
    )
    assert bot.telegram.since(mark, "send_buttons") == []
    assert len(env.events("bot_push")) == before_pushes, "copies are edited, never sent anew"
    assert bot.telegram.since(mark, "answer_callback"), "B1: the tap is answered at once"


def test_W7_yes_tap_from_k_edits_w_copy(env: Env) -> None:
    bot = make_bot(env)
    bot.ask(ist(15, 20, 0))
    (_k, _t, _b, k_mid), (_w, _t2, _b2, w_mid) = bot.questions()
    mark = bot.telegram.mark()
    bot.tap("t:2026-12-15:yes", role="k", at=ist(15, 20, 30))
    assert env.told_cook("2026-12-15") == "yes"
    edits = bot.telegram.since(mark, "edit_message")
    assert (K_CHAT, k_mid, "Answered: Yes.") in edits
    assert (W_CHAT, w_mid, "Answered: Yes (in the other chat).") in edits


def test_W7_double_tap_same_answer_writes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.ask(ist(14, 20, 0))
    bot.tap("t:2026-12-14:no", role="w", at=ist(14, 20, 10))
    before = env.snapshot()
    n_events = len(env.events())
    mark = bot.telegram.mark()
    bot.tap("t:2026-12-14:no", role="w", at=ist(14, 20, 11))
    assert env.snapshot() == before and len(env.events()) == n_events
    assert bot.telegram.since(mark, "send_message") == [], "a double tap gets no message"
    assert len(env.answers()) == 1


def test_W7_other_answer_after_the_first_is_refused_first_answer_counts(env: Env) -> None:
    bot = make_bot(env)
    bot.ask(ist(14, 20, 0))
    _k_q, (_w, _t, _b, w_mid) = bot.questions()
    bot.tap("t:2026-12-14:yes", role="k", at=ist(14, 20, 10))
    before = env.snapshot()

    mark = bot.telegram.mark()
    bot.tap("t:2026-12-14:no", role="w", at=ist(14, 20, 12))

    assert env.snapshot() == before, "8.7: the first answer counts (prd 4.2)"
    assert env.told_cook("2026-12-14") == "yes"
    assert len(env.answers()) == 1
    assert (W_CHAT, ALREADY_TEXT) in bot.telegram.since(mark, "send_message")
    assert (W_CHAT, w_mid, "Answered: Yes.") in bot.telegram.since(mark, "edit_message"), (
        "8.7 step 3: the tapper's copy shows the stored answer"
    )


@pytest.mark.parametrize("day", WINDOW)
def test_W7_answer_any_of_the_last_7_cook_days_by_button(env: Env, day: str) -> None:
    bot = make_bot(env)
    bot.tap(f"t:{day}:no", role="w", at=ist(18, 21, 0))
    assert env.told_cook(day) == "no", f"W7: {day} is inside the last 7 cook days"
    assert env.answers() == [
        {"date": day, "answer": "no", "previous_answer": None, "via": "button"}
    ]
    assert bot.telegram.since(0, "send_message") == []


@pytest.mark.parametrize("case", sorted(OUTSIDE))
def test_W7_tap_outside_the_window_is_too_old_and_changes_nothing(env: Env, case: str) -> None:
    bot = make_bot(env)
    before = env.snapshot()
    bot.tap(f"t:{OUTSIDE[case]}:no", role="w", at=ist(18, 21, 0))
    assert env.snapshot() == before and env.answers() == []
    assert bot.telegram.since(0, "send_message") == [(W_CHAT, TOO_OLD_TEXT)]


def test_W7_tap_from_a_user_who_got_no_question_still_counts(env: Env) -> None:
    bot = make_bot(env, k_told=False, w_told=True)
    bot.ask(ist(14, 20, 0))
    bot.tap("t:2026-12-14:yes", role="k", at=ist(14, 20, 20))
    assert env.told_cook("2026-12-14") == "yes"
    assert len(env.answers()) == 1


@pytest.mark.parametrize(
    "data",
    ["t:", "t:2026-12-14", "t:2026-12-14:maybe", "t:2026-13-01:no", "t:14-12-2026:no", "t:x:y:z"],
)
def test_W7_malformed_t_data_is_ignored(env: Env, data: str) -> None:
    bot = make_bot(env)
    before = env.snapshot()
    mark = bot.telegram.mark()
    bot.tap(data, role="w", at=ist(18, 21, 0))
    assert env.snapshot() == before and env.answers() == []
    assert bot.telegram.outgoing_since(mark) == []


def test_W7_tap_from_another_chat_is_dropped(env: Env) -> None:
    bot = make_bot(env)
    bot.tap("t:2026-12-17:no", role="w", at=ist(18, 21, 0), chat_id=K_CHAT)
    assert env.answers() == [] and env.told_cook("2026-12-17") is None
    assert bot.telegram.since(0) == []


def test_W7_on_callback_and_route_split_t_from_c_and_x(env: Env) -> None:
    bot = make_bot(env)
    w_user = bot.users[W_USER]

    async def go(data: str) -> Any:
        return await bot.told.on_callback(w_user, data)

    with env.clock_mod.frozen(ist(18, 21, 0)):
        assert asyncio.run(go("c:" + "a" * 22)) is False
        assert asyncio.run(go("x:" + "a" * 22)) is False
        assert asyncio.run(go("t:junk")) is True

    seen: list[str] = []

    async def fallback(user: Any, data: str) -> None:
        seen.append(data)

    handler = bot.told.route(fallback)

    async def route(data: str) -> None:
        result = handler(w_user, data)
        if inspect.isawaitable(result):
            await result

    with env.clock_mod.frozen(ist(18, 21, 0)):
        asyncio.run(route("c:" + "b" * 22))
        asyncio.run(route("x:" + "b" * 22))
        asyncio.run(route("t:2026-12-17:no"))
    assert seen == ["c:" + "b" * 22, "x:" + "b" * 22], "8.7: only t: data stays with ToldCook"
    assert env.told_cook("2026-12-17") == "no"


# =================================================================== W7: the week, end to end


def test_W7_week_answers_changes_and_followed_days(env: Env) -> None:
    """Mon 14 to Sat 19 Dec on the fake clock: questions at 20:00, taps, a skip day, an
    unanswered day, and a typed change the next day. v_followed_days reads the latest answer."""
    bot = make_bot(env)
    env.skip_day("2026-12-16", ist(14, 9, 0))  # Wed skipped ahead of time

    # Mon: nobody told the cook (followed).
    assert bot.ask(ist(14, 20, 0)) == 2
    bot.tap("t:2026-12-14:no", role="w", at=ist(14, 20, 15))
    # Tue: someone told the cook.
    assert bot.ask(ist(15, 20, 0)) == 2
    bot.tap("t:2026-12-15:yes", role="k", at=ist(15, 20, 15))
    # Wed: a skip day, no question.
    assert bot.ask(ist(16, 20, 0)) == 0
    # Thu: asked, never answered.
    assert bot.ask(ist(17, 20, 0)) == 2
    # Fri: k taps Yes; w changes it to No the next morning by typing (D7).
    assert bot.ask(ist(18, 20, 0)) == 2
    bot.tap("t:2026-12-18:yes", role="k", at=ist(18, 20, 5))
    assert env.told_cook("2026-12-18") == "yes"

    bot.say(told("2026-12-18", "no"), role="w", at=ist(19, 9, 0))
    _chat, text, pid, _mid = bot.last_proposal()
    assert text == f"Change Friday 18 Dec to: {PHRASE['no']}?"
    assert env.told_cook("2026-12-18") == "yes", "a typed answer is only proposed"
    bot.tap(f"c:{pid}", role="w", at=ist(19, 9, 2))
    assert env.told_cook("2026-12-18") == "no", "W7: an answer can be changed"

    answers = env.answers()
    assert answers[-1] == {
        "date": "2026-12-18",
        "answer": "no",
        "previous_answer": "yes",
        "via": "typed",
    }
    assert [(a["date"], a["answer"]) for a in answers] == [
        ("2026-12-14", "no"),
        ("2026-12-15", "yes"),
        ("2026-12-18", "yes"),
        ("2026-12-18", "no"),
    ]

    rows = env.followed()
    assert rows["2026-12-14"] == (1, "no", 1), "W7: a counted day answered no is followed"
    assert rows["2026-12-15"] == (1, "yes", 0)
    assert rows["2026-12-16"][0] == 0 and rows["2026-12-16"][2] == 0, "W7: a skip day isn't counted"
    assert rows["2026-12-17"] == (1, None, 0), "W7: an unanswered counted day is not followed"
    assert rows["2026-12-18"] == (1, "no", 1), "W7: v_followed_days uses the latest answer"
    assert rows["2026-12-19"] == (1, None, 0)

    with env.connect() as conn:
        week = conn.execute(
            "SELECT counted_days, followed_days FROM v_followed_share_weekly WHERE week_start = ?",
            ("2026-12-14",),
        ).fetchone()
    assert tuple(week) == (5, 2), "Mon, Tue, Thu, Fri, Sat counted; Mon and Fri followed"


def test_W7_change_an_older_day_by_typing_within_the_window(env: Env) -> None:
    bot = make_bot(env)
    bot.tap("t:2026-12-10:yes", role="k", at=ist(18, 10, 0))
    bot.say(told("2026-12-10", "no"), role="k", at=ist(18, 10, 5))
    _chat, text, pid, _mid = bot.last_proposal()
    assert text == f"Change Thursday 10 Dec to: {PHRASE['no']}?"
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 6))
    assert env.told_cook("2026-12-10") == "no"
    assert env.answers()[-1]["previous_answer"] == "yes"
    assert env.followed()["2026-12-10"] == (1, "no", 1)


# =========================================================================== B2: typed told_cook


def test_B2_told_cook_handler_registered(env: Env) -> None:
    bot = make_bot(env)
    assert "told_cook" in bot.proposals.handlers()


@pytest.mark.parametrize(
    ("stored", "proposal", "done"),
    [
        (
            None,
            f"Record for Thursday 17 Dec: {PHRASE['no']}?",
            f"Recorded for Thursday 17 Dec: {PHRASE['no']}.",
        ),
        (
            "yes",
            f"Change Thursday 17 Dec to: {PHRASE['no']}?",
            f"Changed Thursday 17 Dec to: {PHRASE['no']}.",
        ),
    ],
    ids=["first_answer", "change"],
)
def test_B2_typed_told_cook_makes_proposal_and_no_change(
    env: Env, stored: str | None, proposal: str, done: str
) -> None:
    bot = make_bot(env)
    if stored is not None:
        env.set_answer("2026-12-17", stored)
    before = env.snapshot()

    bot.say(told("2026-12-17", "no"), role="k", at=ist(18, 10, 0))

    assert env.snapshot() == before, "B2: proposing told_cook changed something"
    assert env.answers() == [] and env.events("bot_proposal") == []
    chat, text, pid, mid = bot.last_proposal()
    assert chat == K_CHAT and text == proposal, "8.7 render: proposal text written by code"
    rows = env.proposals()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == pid and row["action"] == "told_cook"
    assert row["role"] == "k" and row["chat_ref"] == "k"
    assert row["touched_row"] is None and row["row_version"] is None, "8.7: kind none"
    assert json.loads(row["fields"])["date"] == "2026-12-17"
    assert row["message_id"] == mid and row["outcome"] is None


def test_B2_typed_told_cook_same_answer_is_refused(env: Env) -> None:
    bot = make_bot(env)
    env.set_answer("2026-12-17", "no")
    before = env.snapshot()
    bot.say(told("2026-12-17", "no"), role="k", at=ist(18, 10, 0))
    assert (K_CHAT, f"Thursday 17 Dec already says {PHRASE['no']}.") in bot.telegram.since(
        0, "send_message"
    )
    assert env.proposals() == [] and bot.telegram.since(0, "send_buttons") == []
    assert env.snapshot() == before


@pytest.mark.parametrize("case", sorted(OUTSIDE))
def test_B2_typed_told_cook_outside_window_makes_no_proposal(env: Env, case: str) -> None:
    bot = make_bot(env)
    before = env.snapshot()
    bot.say(told(OUTSIDE[case], "no"), role="k", at=ist(18, 10, 0))
    assert env.proposals() == [] and bot.telegram.since(0, "send_buttons") == []
    assert env.snapshot() == before and env.answers() == []


@pytest.mark.parametrize(
    ("stored", "done", "previous"),
    [
        (None, f"Recorded for Thursday 17 Dec: {PHRASE['no']}.", None),
        ("yes", f"Changed Thursday 17 Dec to: {PHRASE['no']}.", "yes"),
    ],
    ids=["first_answer", "change"],
)
def test_B2_typed_told_cook_confirm_applies_once_with_mirror(
    env: Env, stored: str | None, done: str, previous: str | None
) -> None:
    bot = make_bot(env)
    if stored is not None:
        env.set_answer("2026-12-17", stored)
    bot.say(told("2026-12-17", "no"), role="k", at=ist(18, 10, 0))
    _chat, _text, pid, mid = bot.last_proposal()

    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 3))

    assert env.told_cook("2026-12-17") == "no"
    evs = env.events("told_cook_answered")
    assert [e["payload"] for e in evs] == [
        {"date": "2026-12-17", "answer": "no", "previous_answer": previous, "via": "typed"}
    ]
    assert evs[0]["device_role"] == "household"
    row = env.proposal(pid)
    assert row["outcome"] == "confirmed" and row["decided_at"] is not None
    bp = env.events("bot_proposal")
    assert len(bp) == 1
    assert bp[0]["payload"]["proposal_id"] == pid and bp[0]["payload"]["outcome"] == "confirmed"
    assert bp[0]["payload"]["action"] == "told_cook"
    assert bp[0]["payload"].get("row_version") is None, "8.7: no version recorded"
    assert (K_CHAT, mid, done) in bot.telegram.since(mark, "edit_message")
    assert bot.telegram.since(mark, "send_message") == [
        (W_CHAT, f"{done} (confirmed in the other chat)")
    ], "B7: one mirror line to the other user"
    pushes = env.events("bot_push")
    assert [(e["payload"]["kind"], e["payload"]["user_role"]) for e in pushes] == [("mirror", "w")]

    after = env.snapshot()
    n_events = len(env.events())
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 4))  # double tap
    assert env.snapshot() == after and len(env.events()) == n_events
    assert bot.telegram.outgoing_since(mark) == []


def test_B2_typed_told_cook_cancel_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(told("2026-12-17", "yes"), role="k", at=ist(18, 10, 0))
    _chat, text, pid, mid = bot.last_proposal()
    before = env.snapshot()
    mark = bot.telegram.mark()
    bot.tap(f"x:{pid}", role="k", at=ist(18, 10, 2))
    assert env.snapshot() == before and env.answers() == []
    assert env.proposal(pid)["outcome"] == "cancelled"
    assert (K_CHAT, mid, f"Cancelled: {text}") in bot.telegram.since(mark, "edit_message")
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 3))
    assert env.snapshot() == before and env.answers() == []


def test_B2_typed_told_cook_tap_after_expires_at_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    at = ist(18, 10, 0)
    bot.say(told("2026-12-17", "yes"), role="k", at=at)
    _chat, text, pid, mid = bot.last_proposal()
    before = env.snapshot()
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", at=at + as_td(P(env, "LIFETIME")))
    assert env.snapshot() == before and env.answers() == []
    assert env.proposal(pid)["outcome"] == "expired"
    assert (K_CHAT, mid, f"Expired: {text}") in bot.telegram.since(mark, "edit_message")
    assert (K_CHAT, P(env, "EXPIRED_TAP")) in bot.telegram.since(mark, "send_message")


def test_B2_typed_told_cook_other_users_tap_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(told("2026-12-17", "yes"), role="k", at=ist(18, 10, 0))
    _chat, _text, pid, _mid = bot.last_proposal()
    before = env.snapshot()
    for data in (f"c:{pid}", f"x:{pid}"):
        mark = bot.telegram.mark()
        bot.tap(data, role="w", at=ist(18, 10, 2))
        assert bot.telegram.outgoing_since(mark) == []
    assert env.snapshot() == before and env.answers() == []
    assert env.proposal(pid)["outcome"] is None
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 3))  # control: still open for k
    assert env.told_cook("2026-12-17") == "yes"


def test_B2_typed_told_cook_tap_from_another_chat_changes_nothing(env: Env) -> None:
    bot = make_bot(env)
    bot.say(told("2026-12-17", "yes"), role="k", at=ist(18, 10, 0))
    _chat, _text, pid, _mid = bot.last_proposal()
    before = env.snapshot()
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 2), chat_id=W_CHAT)
    assert bot.telegram.since(mark) == []
    assert env.snapshot() == before and env.proposal(pid)["outcome"] is None


def test_B2_typed_told_cook_has_no_version_check(env: Env) -> None:
    """A button answer lands between proposing and Confirm: not stale (prd 5.7 rule 2), the
    typed answer is applied over it with previous_answer the button's."""
    bot = make_bot(env)
    bot.say(told("2026-12-17", "no"), role="k", at=ist(18, 10, 0))
    _chat, _text, pid, _mid = bot.last_proposal()
    bot.tap("t:2026-12-17:yes", role="w", at=ist(18, 10, 1))
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 2))
    assert env.proposal(pid)["outcome"] == "confirmed"
    assert env.told_cook("2026-12-17") == "no"
    assert env.answers()[-1] == {
        "date": "2026-12-17",
        "answer": "no",
        "previous_answer": "yes",
        "via": "typed",
    }


def test_B2_typed_told_cook_already_matching_at_confirm_writes_no_event(env: Env) -> None:
    bot = make_bot(env)
    bot.say(told("2026-12-17", "no"), role="k", at=ist(18, 10, 0))
    _chat, _text, pid, _mid = bot.last_proposal()
    bot.tap("t:2026-12-17:no", role="w", at=ist(18, 10, 1))
    assert len(env.answers()) == 1
    bot.tap(f"c:{pid}", role="k", at=ist(18, 10, 2))
    assert env.told_cook("2026-12-17") == "no"
    assert len(env.answers()) == 1, "8.7 apply: the stored answer equals the field -> nothing"


def test_B2_typed_told_cook_confirmed_after_the_window_moved_is_stale(env: Env) -> None:
    bot = make_bot(env)
    bot.say(told("2026-12-10", "no"), role="k", at=ist(18, 23, 50))  # window start on Fri 18
    _chat, text, pid, mid = bot.last_proposal()
    before = env.snapshot()
    mark = bot.telegram.mark()
    bot.tap(f"c:{pid}", role="k", at=ist(19, 0, 5))  # Sat 19: window start is now Fri 11
    assert env.snapshot() == before and env.answers() == []
    assert env.proposal(pid)["outcome"] == "stale"
    assert (K_CHAT, mid, f"Not applied: {text}") in bot.telegram.since(mark, "edit_message")
    assert (K_CHAT, P(env, "OUT_OF_WINDOW")) in bot.telegram.since(mark, "send_message")
