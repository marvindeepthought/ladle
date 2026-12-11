"""P5 Fallback messages and anti-bloat (GitHub issue #32, specs/issues.md P5).

Criteria (prd 12 "Week and planner"); each test name carries its ID:

    W10  Unit: Sunday 21:00 with no bill and an empty pantry -> plan made from the usual haul
         list, and one fallback message.  (P5 owns the message part; the plan part is P3's.)
    W12  Unit: week plan with no bill -> one fallback message to the people set in open item 9,
         naming the cause; a normal week plan and a normal daily check -> no message.
    W13  Unit: a slot filled by code after retries, or a relaxed rule -> one fallback message
         naming the slot and reason; two fallbacks in one run -> one message.
    W15  Unit: the same fallback cause on 3 consecutive runs -> one message; a fallback at
         23:00 from the daily check -> sent at 07:00; a fourth unprompted message in a week ->
         an alert to Kirushanth.

prd 5.1 steps 6 and 7 (Telegram only on fallback; keeping it lean), open item 9 (both users).

Interface contract: specs/tech-design.md 6.9 (with 11.2 kind `push_budget`, 6.5, 6.6, 6.2,
8.1, F5's clock 6.1). Names used, and only these:

    app/bot/notify.py
        FALLBACK_KINDS = ("week_plan", "daily_check", "bill_auto_apply")
        Cause(code, date, slot)
        causes(conn, run_id) -> tuple[Cause, ...]
        render(kind, causes) -> str
        await send_due(db_path, client, users) -> int
        run_loop  (coroutine function; started by app.main beside the poller)
    app/alerts.py
        PUSH_BUDGET = 3, push_budget(conn) -> None, evaluate(conn), send_pending(...)
    app/planner.py
        store_plan(conn, result, *, job, run_id=None), store_replan(..., run_id=None)
        (run_id saved as plans.inputs["run_id"]); plan_slots, run_outcome (6.5)
    app/daily_check.py run(db_path) (passes its run id to store_replan, 6.9)
    app/bot/poller.py load_users (B1), app/clock.py frozen (F5), app/events.py record (F2)

Test-author choices where the contract is open (stated so a reviewer can check them):
- Database: built by booting the F1 app on a temp file (startup runs every migration), then
  importing acceptance/fixtures/p5/catalog.json (synthetic, a copy of P4's) with F4's script.
  TELEGRAM_BOT_TOKEN and BOT_USERS are unset, so the app starts no loop of its own.
- `runs` rows for week_plan are inserted with SQL, because P3 (the week plan job) is not built
  yet; their timestamps use the form F3's `start_run`/`end_run` write (UTC, milliseconds,
  `+00:00`). daily_check rows come from P4's real job where a test needs the job itself.
- A run's slots are linked either through the real `planner.store_plan(..., run_id=)` /
  `daily_check.run`, or (for the notify unit tests) by a `plans` row whose `inputs` holds
  `run_id` plus a `plan_generated` event written with F2's `events.record` naming that plan
  version, which is exactly what 6.9 says P5 reads.
- The message is two lines joined by a newline; the test compares the whole text.
- Weekday names are `%a` in the C locale (Mon, Tue, ...), as 6.9 gives them.
- `fallback_notices.sent_at` is only checked for NULL or not NULL; its value's form is open.
- Quiet hours: 22:00 is quiet and 07:00 sends (6.9 "from 22:00 to 07:00"; "the first check
  from 07:00"). The "too old" boundary (exactly 24 h) is not tested; minutes either side are.
- Not checked here (stated in the PR): `run_loop`'s 5-minute timing and its start beside the
  poller in `app.main` (they need real time and the bot secrets; only that `run_loop` is a
  coroutine function is checked); that daily_check inserts its runs row at the start of the
  write transaction (not observable from outside; the link run -> plan is checked instead);
  and whether the weekly cost line counts toward the budget (prd open item 12 says it does,
  tech-design 6.9 says it does not; left for Kirushanth, so no test pins either reading).

Every Telegram call goes to a fake client; the planner's model is a fake `call`. No network
(the H7 plugin would fail the run). IDs and dish names are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import os
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG = Path(__file__).resolve().parent / "fixtures" / "p5" / "catalog.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (B1's format, tech-design 8.1): K is the admin (Kirushanth), W is not.
K_USER, K_CHAT = 5_910_001, 5_910_001
W_USER, W_CHAT = 5_910_002, 5_920_002
LEAK_MARKER = "p5-marker-must-not-reach-a-log"


def _users_raw() -> str:
    return json.dumps(
        [
            {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True,
             "told_cook": False},
            {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False,
             "told_cook": True},
        ]
    )  # fmt: skip


SUN_13 = date(2026, 12, 13)
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)
THU = date(2026, 12, 17)
FRI = date(2026, 12, 18)
SAT = date(2026, 12, 19)
SUN = date(2026, 12, 20)


def ist(d: date, h: int, mi: int = 0, s: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, h, mi, s, tzinfo=IST)


STAPLES = ("rice", "lentils", "oil", "flour")

# P4's stored week (P5's copy of the catalog): Wednesday lunch breaks the flour note.
WEEK: tuple[tuple[date, str, str], ...] = (
    (MON, "lunch", "Amari Rice"),
    (MON, "dinner", "Bevo Dal"),
    (TUE, "lunch", "Fara Roti"),
    (TUE, "dinner", "Cira Kanji"),
    (WED, "lunch", "Fenu Puttu"),
    (WED, "dinner", "Dumo Pongal"),
    (THU, "lunch", "Firo Adai"),
    (THU, "dinner", "Eli Bowl"),
    (FRI, "lunch", "Gova Stew"),
    (FRI, "dinner", "Hiri Plate"),
    (SAT, "lunch", "Ivu Mash"),
    (SAT, "dinner", "Jora Kootu"),
)

# --- the fixed texts of tech-design 6.9 --------------------------------------------------

LINE2 = {
    "week_plan": "The week is on the kitchen screen; ask the bot to swap anything.",
    "daily_check": "Tomorrow's meals are on the kitchen screen; ask the bot to swap anything.",
    "bill_auto_apply": "Its lines are in spend and pantry as read; tell the bot to fix any.",
}
LABEL = {"week_plan": "week plan", "daily_check": "tomorrow's check", "bill_auto_apply": "bill"}
NO_BILL = "no bill by 9 PM, so it planned from the pantry and the usual haul"
INVALID_BILL_PLAN = "the bill failed its check, so it planned from the pantry and the usual haul"
INVALID_BILL_APPLY = "a bill that failed its check was used as read after 24 hours"
CAP = "the model budget ran out, so code planned alone"
MODEL_ERROR = "the model failed, so code planned alone"
PUSH_BUDGET_MESSAGE = (
    "Too many messages: someone got over 3 unprompted messages in 7 days; cut a message type."
)


def text(kind: str, *parts: str) -> str:
    return f"Ladle {LABEL[kind]}: {'; '.join(parts)}.\n{LINE2[kind]}"


# --------------------------------------------------------------------------- fakes


@dataclass
class FakeTelegram:
    """Fake TelegramClient (tech-design 8.1): records sends; can fail for chosen chats."""

    fail_chats: set[int] = field(default_factory=set)
    sends: list[tuple[int, str]] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        raise AssertionError("P5: the fallback notice must not fetch updates")

    async def send_message(self, chat_id: int, text: str) -> None:
        if chat_id in self.fail_chats:
            self.failed.append((chat_id, text))
            raise RuntimeError(f"synthetic telegram failure {LEAK_MARKER}")
        self.sends.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        raise AssertionError("P5: the fallback notice must not answer callbacks")

    def to(self, chat_id: int) -> list[str]:
        return [t for c, t in self.sends if c == chat_id]


def _model_message(text_: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text=text_)],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class FakeCall:
    """A planner `call` (6.5) that always answers unreadable output, so code fills."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(
        self, messages: Any, tools: Any = None, tool_choice: Any = None, output_format: Any = None
    ) -> SimpleNamespace:
        self.calls += 1
        return SimpleNamespace(
            message=_model_message("not the plan json"), call_id=self.calls, cost_usd=0.0
        )


# --------------------------------------------------------------------------- env


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, what: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"P5: cannot import {name} ({what}): {exc!r}")


def _need(module: ModuleType, *names: str) -> None:
    missing = [n for n in names if not hasattr(module, n)]
    if missing:
        pytest.fail(f"P5: {module.__name__} lacks {missing} (tech-design 6.9 interface)")


def _ts(when: datetime) -> str:
    """UTC in the form F3's start_run/end_run write."""
    u = when.astimezone(UTC)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + f"{u.microsecond // 1000:03d}+00:00"


@dataclass(frozen=True)
class SlotSpec:
    day: date
    slot: str
    dish: str
    filled_by_code: bool = False
    relaxations: tuple[str, ...] = ()


@dataclass
class Env:
    db_path: Path
    ids: dict[str, int]
    clock: ModuleType
    events: ModuleType
    alerts: ModuleType
    poller: ModuleType

    @property
    def notify(self) -> ModuleType:
        module = _import("app.bot.notify", "fallback notices, tech-design 6.9")
        _need(module, "FALLBACK_KINDS", "Cause", "causes", "render", "send_due", "run_loop")
        return module

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def users(self) -> Any:
        return self.poller.load_users(_users_raw())

    # --- writers

    def run(
        self,
        kind: str,
        outcome: str | None,
        ended: datetime | None,
        *,
        started: datetime | None = None,
    ) -> int:
        """One `runs` row (F3's table) for a job run that ended at `ended`."""
        start = started or (ended - timedelta(minutes=1) if ended else ist(MON, 9))
        with self.conn() as conn:
            cur = conn.execute(
                "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
                " VALUES (?, ?, ?, 0, 0, ?)",
                (kind, _ts(start), _ts(ended) if ended else None, outcome),
            )
            return int(cur.lastrowid or 0)

    def link(self, run_id: int, job: str, slots: Sequence[SlotSpec], at: datetime) -> int:
        """A plans row with inputs.run_id plus its plan_generated event (what 6.9 reads)."""
        with self.clock.frozen(at), self.conn() as conn:
            cur = conn.execute(
                "INSERT INTO plans (created_at, job, inputs) VALUES (?, ?, ?)",
                (_ts(at), job, json.dumps({"slots": len(slots), "run_id": run_id})),
            )
            version = int(cur.lastrowid or 0)
            raw = {
                "event_id": str(uuid.uuid4()),
                "type": "plan_generated",
                "device_role": "system",
                "app_version": "0.0.0-test",
                "device_ts": at.isoformat(),
                "payload": {
                    "job": job,
                    "plan_version": version,
                    "slots": [
                        {
                            "date": s.day.isoformat(),
                            "slot": s.slot,
                            "candidates": [{"dish_id": self.ids[s.dish], "score": 1.0}],
                            "chosen": [self.ids[s.dish]],
                            "reason": "Not cooked recently.",
                            "rule_failures": ["bad_output"] if s.filled_by_code else [],
                            "retries": 2 if s.filled_by_code else 0,
                            "relaxations": list(s.relaxations),
                            "filled_by_code": s.filled_by_code,
                        }
                        for s in slots
                    ],
                },
            }
            assert self.events.record(conn, raw) is True, "P5 fixture: plan_generated refused"
        return version

    def push(
        self, kind: str, at: datetime, role: str, *, delivered: bool = True, run_id: int | None = 1
    ) -> None:
        """A bot_push event (prd 8.1) recorded at `at`."""
        raw = {
            "event_id": str(uuid.uuid4()),
            "type": "bot_push",
            "device_role": "system",
            "app_version": "0.0.0-test",
            "device_ts": at.isoformat(),
            "payload": {
                "kind": kind,
                "job_run_id": run_id,
                "delivered": delivered,
                "user_role": role,
            },
        }
        with self.clock.frozen(at), self.conn() as conn:
            assert self.events.record(conn, raw) is True, "P5 fixture: bot_push refused"

    # --- actions

    def send(self, client: FakeTelegram, at: datetime, users: Any = None) -> int:
        notify = self.notify
        users = self.users() if users is None else users
        with self.clock.frozen(at):
            return int(asyncio.run(notify.send_due(self.db_path, client, users)))

    def evaluate_alerts(self, at: datetime) -> None:
        with self.clock.frozen(at), self.conn() as conn:
            self.alerts.evaluate(conn)

    def send_alerts(self, client: FakeTelegram, at: datetime) -> int:
        with self.clock.frozen(at):
            return int(asyncio.run(self.alerts.send_pending(self.db_path, client, self.users())))

    # --- reads

    def notices(self) -> dict[int, dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute("SELECT run_id, reasons, sent_at FROM fallback_notices").fetchall()
        return {int(r): {"reasons": json.loads(x), "sent_at": s} for r, x, s in rows}

    def pushes(self, kind: str = "fallback") -> list[dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute(
                "SELECT payload, device_role FROM events WHERE type = 'bot_push' ORDER BY rowid"
            ).fetchall()
        out = [dict(json.loads(p), _device_role=role) for p, role in rows]
        return [p for p in out if p.get("kind") == kind]

    def alert_row(self, kind: str) -> dict[str, Any] | None:
        with self.conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM alerts WHERE kind = ? ORDER BY id DESC LIMIT 1", (kind,)
            ).fetchone()
        return dict(row) if row is not None else None

    def all_events_text(self) -> str:
        with self.conn() as conn:
            rows = conn.execute("SELECT type, payload FROM events").fetchall()
        return json.dumps([list(r) for r in rows])


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:
        m.setenv(DB_ENV, str(db_path))
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"P5: cannot import app.main to build the fixture database: {exc!r}")
        with TestClient(module.app):
            pass


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env=dict(os.environ, **{DB_ENV: str(db_path)}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"P5 fixture: catalog import failed:\n{result.stdout}"
    conn = sqlite3.connect(db_path)
    try:
        for item in STAPLES:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, 'staple', 180, 0, 1)",
                (item,),
            )
        conn.commit()
        ids = {name: i for i, name in conn.execute("SELECT id, name_en FROM dishes")}
    finally:
        conn.close()
    _purge_app_modules(monkeypatch)
    monkeypatch.setenv(DB_ENV, str(db_path))
    yield Env(
        db_path=db_path,
        ids=ids,
        clock=_import("app.clock", "the fake clock, F5"),
        events=_import("app.events", "the event store, F2"),
        alerts=_import("app.alerts", "alerts, A1"),
        poller=_import("app.bot.poller", "B1 users"),
    )


def _seed_week(env: Env, *, note: bool = True) -> None:
    """P4's stored week (plan version 1) and, by default, the flour note open from Tuesday."""
    with env.conn() as conn:
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs)"
            " VALUES (1, '2026-12-13T15:30:00.000+00:00', 'week_plan', '{}')"
        )
        for d, s, name in WEEK:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, ?, 0, ?, 1, 1, 0, 'planned', 'synthetic')",
                (d.isoformat(), s, env.ids[name]),
            )
        if note:
            conn.execute(
                "INSERT INTO notes (text, type, payload, effective_from, expires_on,"
                " created_by_role) VALUES ('synthetic note', 'exclude_item', ?, ?, ?, 'k')",
                (json.dumps({"item": "flour"}), TUE.isoformat(), SUN.isoformat()),
            )


def _both(client: FakeTelegram, expected: str, label: str) -> None:
    assert client.sends == [(K_CHAT, expected), (W_CHAT, expected)], (
        f"{label}: one message to each of both users (open item 9), k first, with the 6.9 "
        f"text {expected!r}; got {client.sends}"
    )


def _budget_sends(client: FakeTelegram) -> list[tuple[int, str]]:
    """The push_budget messages only (other alerts, such as no_plan, may be open too)."""
    return [(c, t) for c, t in client.sends if PUSH_BUDGET_MESSAGE in t]


def _no_dish_names(env: Env, client: FakeTelegram, label: str) -> None:
    with env.conn() as conn:
        names = [n for row in conn.execute("SELECT name_en, name_ta FROM dishes") for n in row]
    for _, sent in client.sends:
        hits = [n for n in names if n and n in sent]
        assert not hits, f"{label}: a fallback message names a dish {hits} (6.9: never)"


# =========================================================================================
# W10: the message part of the Sunday 21:00 no-bill week plan
# =========================================================================================


def test_W10_sunday_9pm_week_plan_without_bill_sends_one_fallback_message(env: Env) -> None:
    run_id = env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 0, 40))
    client = FakeTelegram()

    sent = env.send(client, ist(SUN_13, 21, 2))

    _both(client, text("week_plan", NO_BILL), "W10")
    assert sent == 2, f"W10: send_due returns the messages sent (2), got {sent}"
    assert env.notices()[run_id]["sent_at"] is not None, "W10: the notice row is written on send"

    again = FakeTelegram()
    assert env.send(again, ist(SUN_13, 21, 7)) == 0 and again.sends == [], (
        "W10: one fallback message per run; the next check sends nothing"
    )


# =========================================================================================
# W12: who gets a message, naming the cause; clean runs get none
# =========================================================================================


def test_W12_week_plan_without_bill_one_message_to_both_naming_the_cause(env: Env) -> None:
    run_id = env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 1))
    client = FakeTelegram()

    env.send(client, ist(SUN_13, 21, 5))

    _both(client, text("week_plan", NO_BILL), "W12")
    note = env.notices()[run_id]
    assert note["reasons"] == ["no_bill"], f"W12: reasons are the outcome codes; got {note}"
    pushes = env.pushes()
    assert [(p["user_role"], p["delivered"], p["job_run_id"]) for p in pushes] == [
        ("k", True, run_id),
        ("w", True, run_id),
    ], f"W12: one bot_push (kind fallback) per recipient, prd 5.1 step 7; got {pushes}"
    assert all(p["_device_role"] == "system" for p in pushes), "W12: bot_push is a system event"


@pytest.mark.parametrize("kind", ["week_plan", "daily_check"])
def test_W12_normal_week_plan_or_daily_check_sends_no_message(env: Env, kind: str) -> None:
    env.run(kind, "ok", ist(MON, 20, 0, 30))
    client = FakeTelegram()

    sent = env.send(client, ist(MON, 20, 3))

    assert sent == 0 and client.sends == [], (
        f"W12: a {kind} run that ran normally sends nothing (prd 5.1 step 6); got {client.sends}"
    )
    assert env.notices() == {}, "W12: a clean run gets no fallback_notices row"
    assert env.pushes() == [], "W12: a clean run writes no bot_push"


def test_W12_normal_daily_check_job_sends_no_message(env: Env) -> None:
    """The real P4 job on a week that breaks nothing: its run is `ok`, so P5 sends nothing."""
    _seed_week(env, note=False)
    daily_check = _import("app.daily_check", "the daily check job, P4")
    with env.clock.frozen(ist(TUE, 20)):
        out = daily_check.run(env.db_path)
    assert out.outcome == "ok", f"W12 fixture: the clean week should check ok: {out}"
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 4))

    assert client.sends == [], f"W12: a normal daily check sends nothing; got {client.sends}"
    assert env.notices() == {}


@pytest.mark.parametrize(
    ("kind", "outcome", "ended"),
    [
        ("daily_check", "error", True),
        ("daily_check", None, True),
        ("daily_check", "fallback:cap", False),  # still running
        ("week_plan", "skipped", True),
        ("swap", "fallback:filled_by_code", True),  # not a fallback kind
        ("cost_weekly", "fallback:cap", True),
    ],
)
def test_W12_only_ended_fallback_runs_of_the_three_kinds_get_a_message(
    env: Env, kind: str, outcome: str | None, ended: bool
) -> None:
    end = ist(MON, 20, 0, 30)
    env.run(kind, outcome, end if ended else None, started=end - timedelta(minutes=1))
    client = FakeTelegram()

    env.send(client, ist(MON, 20, 3))

    assert client.sends == [], (
        f"W12: run kind {kind!r} outcome {outcome!r} ended {ended} must get no message "
        f"(6.9 Which runs); got {client.sends}"
    )
    assert env.pushes() == []


def test_W12_fallback_kinds_are_the_three_jobs(env: Env) -> None:
    notify = env.notify
    assert tuple(notify.FALLBACK_KINDS) == ("week_plan", "daily_check", "bill_auto_apply"), (
        f"W12: notify.FALLBACK_KINDS (6.9); got {notify.FALLBACK_KINDS!r}"
    )
    assert inspect.iscoroutinefunction(notify.run_loop), "W12: notify.run_loop is async (6.9)"
    assert inspect.iscoroutinefunction(notify.send_due), "W12: notify.send_due is async (6.9)"


@pytest.mark.parametrize(
    ("kind", "outcome", "part"),
    [
        ("week_plan", "fallback:no_bill", NO_BILL),
        ("week_plan", "fallback:invalid_bill", INVALID_BILL_PLAN),
        ("week_plan", "fallback:cap", CAP),
        ("week_plan", "fallback:model_error", MODEL_ERROR),
        ("daily_check", "fallback:cap", CAP),
        ("daily_check", "fallback:model_error", MODEL_ERROR),
        ("bill_auto_apply", "fallback:invalid_bill", INVALID_BILL_APPLY),
    ],
)
def test_W12_message_names_the_cause_in_fixed_words(
    env: Env, kind: str, outcome: str, part: str
) -> None:
    env.run(kind, outcome, ist(TUE, 10))
    client = FakeTelegram()

    env.send(client, ist(TUE, 10, 2))

    _both(client, text(kind, part), f"W12 {kind} {outcome}")


def test_W12_render_gives_the_two_line_text(env: Env) -> None:
    notify = env.notify
    rendered = notify.render("week_plan", (notify.Cause("no_bill", None, None),))
    assert rendered == text("week_plan", NO_BILL), f"W12: render (6.9); got {rendered!r}"
    assert len(rendered.split("\n")) == 2, "W12: at most 2 lines (prd 5.1 step 7)"
    bill = notify.render("bill_auto_apply", (notify.Cause("invalid_bill", None, None),))
    assert bill == text("bill_auto_apply", INVALID_BILL_APPLY), f"W12: got {bill!r}"


@pytest.mark.parametrize("outcome", ["fallback:unfilled", "fallback:mystery_code"])
def test_W12_unfilled_and_unknown_codes_are_never_messaged(env: Env, outcome: str) -> None:
    env.run("daily_check", outcome, ist(TUE, 20, 1))
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 4))

    assert client.sends == [], (
        f"W12: {outcome!r} names no message code (a day left unplanned is the no_plan alert, "
        f"prd 5.1 step 6); got {client.sends}"
    )
    assert env.pushes() == []


def test_W12_unknown_and_unfilled_codes_are_left_out_of_a_message(env: Env) -> None:
    run_id = env.run("daily_check", "fallback:mystery_code,cap,unfilled", ist(TUE, 20, 1))
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 4))

    _both(client, text("daily_check", CAP), "W12")
    assert env.notices()[run_id]["reasons"] == ["mystery_code", "cap", "unfilled"], (
        "W12: fallback_notices.reasons holds the run's outcome codes in outcome order (6.9)"
    )


def test_W12_all_sends_failed_writes_nothing_and_retries(env: Env) -> None:
    run_id = env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 1))
    down = FakeTelegram(fail_chats={K_CHAT, W_CHAT})

    sent = env.send(down, ist(SUN_13, 21, 5))

    assert sent == 0, f"W12: nothing was delivered; send_due returned {sent}"
    assert env.notices() == {} and env.pushes() == [], (
        "W12: when every send fails nothing is written, so the run is tried again (6.9)"
    )
    client = FakeTelegram()
    env.send(client, ist(SUN_13, 21, 10))
    _both(client, text("week_plan", NO_BILL), "W12 retry")
    assert run_id in env.notices()


def test_W12_partly_failed_send_is_logged_undelivered_and_not_retried(env: Env) -> None:
    run_id = env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 1))
    half = FakeTelegram(fail_chats={W_CHAT})

    sent = env.send(half, ist(SUN_13, 21, 5))

    assert sent == 1 and half.to(K_CHAT) == [text("week_plan", NO_BILL)], (
        f"W12: k's send worked; got sent={sent}, {half.sends}"
    )
    assert run_id in env.notices(), "W12: one send worked, so the run is decided"
    roles = sorted((p["user_role"], p["delivered"]) for p in env.pushes())
    assert roles == [("k", True), ("w", False)], f"W12: bot_push delivered per recipient: {roles}"
    later = FakeTelegram()
    assert env.send(later, ist(SUN_13, 21, 10)) == 0 and later.sends == [], (
        "W12: a recipient whose send failed while another's worked is not retried (6.9)"
    )


def test_W12_no_users_sends_and_writes_nothing(env: Env) -> None:
    env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 1))
    client = FakeTelegram()

    sent = env.send(client, ist(SUN_13, 21, 5), users={})

    assert sent == 0 and client.sends == []
    assert env.notices() == {} and env.pushes() == [], "W12: with no users nothing is written"


def test_W12_no_chat_id_or_text_in_logs_or_events(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.run("week_plan", "fallback:no_bill", ist(SUN_13, 21, 1))
    client = FakeTelegram(fail_chats={W_CHAT})

    with caplog.at_level(logging.DEBUG):
        env.send(client, ist(SUN_13, 21, 5))

    logged = caplog.text
    for secret in (str(K_CHAT), str(W_CHAT), str(W_USER), LEAK_MARKER, NO_BILL):
        assert secret not in logged, f"W12: a log holds {secret!r} (6.9: errors by type only)"
    stored = env.all_events_text()
    for secret in (str(K_CHAT), str(W_CHAT), str(W_USER), NO_BILL):
        assert secret not in stored, f"W12: an event holds {secret!r} (prd 8.6)"


# =========================================================================================
# W13: a slot filled by code, or a relaxed rule, named with its slot; one message per run
# =========================================================================================


def test_W13_slot_filled_by_code_after_retries_is_named(env: Env) -> None:
    planner = _import("app.planner", "the planner, P2")
    rules = _import("app.rules", "hard rules, P1")
    call = FakeCall()
    at = ist(SUN_13, 21, 0, 30)
    with env.conn() as conn:
        ctx = rules.load_context(conn, MON)
    result = planner.plan_slots(ctx, [(TUE, "lunch")], call=call)
    assert call.calls == 3, f"W13 fixture: 2 retries after the first answer; calls {call.calls}"
    assert tuple(result.fallback) == ("filled_by_code",), f"W13 fixture: {result.fallback}"
    outcome = planner.run_outcome(result)

    run_id = env.run("week_plan", outcome, at)
    with env.clock.frozen(at), env.conn() as conn:
        try:
            version = planner.store_plan(conn, result, job="week_plan", run_id=run_id)
        except TypeError as exc:
            pytest.fail(f"W13: planner.store_plan takes run_id (6.9): {exc!r}")
        inputs = json.loads(
            conn.execute("SELECT inputs FROM plans WHERE version = ?", (version,)).fetchone()[0]
        )
    assert inputs.get("run_id") == run_id, f"W13: plans.inputs['run_id'] (6.9); got {inputs}"
    assert {"slots", "retries", "fallback"} <= set(inputs), "W13: P2's inputs are kept"

    client = FakeTelegram()
    env.send(client, ist(SUN_13, 21, 3))

    _both(client, text("week_plan", "code filled Tue lunch"), "W13")
    _no_dish_names(env, client, "W13")


def test_W13_relaxed_rule_is_named_with_its_slot(env: Env) -> None:
    at = ist(SUN_13, 21, 0, 30)
    run_id = env.run("week_plan", "fallback:filled_by_code,relaxation", at)
    env.link(
        run_id,
        "week_plan",
        [
            SlotSpec(WED, "lunch", "Kepa Rice"),
            SlotSpec(WED, "dinner", "Lomi Dal", filled_by_code=True, relaxations=("shorten_gap",)),
        ],
        at,
    )
    client = FakeTelegram()

    env.send(client, ist(SUN_13, 21, 3))

    _both(
        client,
        text("week_plan", "code filled Wed dinner", "rules were relaxed for Wed dinner"),
        "W13",
    )
    _no_dish_names(env, client, "W13")


def test_W13_two_fallbacks_in_one_run_one_message(env: Env) -> None:
    at = ist(SUN_13, 21, 0, 30)
    run_id = env.run("week_plan", "fallback:filled_by_code,no_bill", at)
    env.link(
        run_id,
        "week_plan",
        [
            SlotSpec(TUE, "dinner", "Bevo Dal", filled_by_code=True),
            SlotSpec(MON, "lunch", "Amari Rice"),
            SlotSpec(TUE, "lunch", "Cira Kanji", filled_by_code=True),
        ],
        at,
    )
    client = FakeTelegram()

    sent = env.send(client, ist(SUN_13, 21, 3))

    _both(client, text("week_plan", NO_BILL, "code filled Tue lunch, Tue dinner"), "W13")
    assert sent == 2, "W13: two fallbacks in one run are one message per person"
    assert len(env.pushes()) == 2


def test_W13_daily_check_code_fill_links_its_run_and_names_the_slot(env: Env) -> None:
    _seed_week(env)
    daily_check = _import("app.daily_check", "the daily check job, P4")
    with env.clock.frozen(ist(TUE, 20)):
        out = daily_check.run(env.db_path)
    assert out.outcome and "filled_by_code" in out.outcome, f"W13 fixture: {out}"
    with env.conn() as conn:
        inputs = json.loads(
            conn.execute(
                "SELECT inputs FROM plans WHERE version = ?", (out.plan_version,)
            ).fetchone()[0]
        )
    assert inputs.get("run_id") == out.run_id, (
        f"W13: daily_check passes its run id to store_replan (6.9); plans.inputs {inputs}"
    )
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 4))

    _both(client, text("daily_check", "code filled Wed lunch"), "W13")
    _no_dish_names(env, client, "W13")


def test_W13_store_replan_takes_run_id(env: Env) -> None:
    _seed_week(env)
    planner = _import("app.planner", "the planner, P2/P4")
    at = ist(TUE, 20)
    with env.clock.frozen(at), env.conn() as conn:
        result = planner.replan_day(conn, WED, ["lunch"])
        run_id = env.run("daily_check", planner.run_outcome(result), at)
        try:
            version = planner.store_replan(conn, result, job="daily_check", run_id=run_id)
        except TypeError as exc:
            pytest.fail(f"W13: planner.store_replan takes run_id (6.9): {exc!r}")
        inputs = json.loads(
            conn.execute("SELECT inputs FROM plans WHERE version = ?", (version,)).fetchone()[0]
        )
    assert inputs.get("run_id") == run_id, f"W13: plans.inputs['run_id'] (6.9); got {inputs}"


def test_W13_slot_code_with_no_linked_slot_says_some_meals(env: Env) -> None:
    env.run("daily_check", "fallback:filled_by_code,relaxation", ist(TUE, 20, 1))
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 4))

    _both(
        client,
        text("daily_check", "code filled some meals", "rules were relaxed for some meals"),
        "W13",
    )


def test_W13_causes_are_ordered_by_code_then_date_and_slot(env: Env) -> None:
    notify = env.notify
    at = ist(SUN_13, 21, 0, 30)
    run_id = env.run("week_plan", "fallback:relaxation,filled_by_code,cap,no_bill", at)
    env.link(
        run_id,
        "week_plan",
        [
            SlotSpec(WED, "dinner", "Bevo Dal", filled_by_code=True, relaxations=("drop_rule_4",)),
            SlotSpec(TUE, "dinner", "Cira Kanji", filled_by_code=True),
            SlotSpec(WED, "lunch", "Kepa Rice", filled_by_code=True),
            SlotSpec(MON, "lunch", "Amari Rice"),
        ],
        at,
    )
    with env.conn() as conn:
        got = notify.causes(conn, run_id)

    assert [(c.code, c.date, c.slot) for c in got] == [
        ("no_bill", None, None),
        ("cap", None, None),
        ("filled_by_code", TUE, "dinner"),
        ("filled_by_code", WED, "lunch"),
        ("filled_by_code", WED, "dinner"),
        ("relaxation", WED, "dinner"),
    ], f"W13: notify.causes order and fields (6.9); got {got}"
    rendered = notify.render("week_plan", got)
    assert rendered == text(
        "week_plan",
        NO_BILL,
        CAP,
        "code filled Tue dinner, Wed lunch, Wed dinner",
        "rules were relaxed for Wed dinner",
    ), f"W13: got {rendered!r}"


# =========================================================================================
# W15: same cause sent once; quiet hours; the push budget alert
# =========================================================================================


def test_W15_same_cause_on_three_consecutive_runs_one_message(env: Env) -> None:
    client = FakeTelegram()
    run_ids = []
    for day in (MON, TUE, WED):
        run_ids.append(env.run("daily_check", "fallback:cap", ist(day, 20, 0, 30)))
        env.send(client, ist(day, 20, 3))

    _both(client, text("daily_check", CAP), "W15: the same cause on 3 runs")
    notices = env.notices()
    assert notices[run_ids[0]]["sent_at"] is not None
    for rid in run_ids[1:]:
        assert rid in notices and notices[rid]["sent_at"] is None, (
            f"W15: a repeat is decided quiet (row with sent_at NULL, 6.9); got {notices}"
        )

    # A clean run clears the cause; the next fallback sends again.
    env.run("daily_check", "ok", ist(THU, 20, 0, 30))
    env.send(client, ist(THU, 20, 3))
    env.run("daily_check", "fallback:cap", ist(FRI, 20, 0, 30))
    env.send(client, ist(FRI, 20, 3))
    assert len(client.to(K_CHAT)) == 2 and len(client.to(W_CHAT)) == 2, (
        f"W15: after a clean run the same cause sends again; got {client.sends}"
    )


def test_W15_failed_run_neither_repeats_nor_clears_a_cause(env: Env) -> None:
    client = FakeTelegram()
    env.run("daily_check", "fallback:model_error", ist(MON, 20, 0, 30))
    env.send(client, ist(MON, 20, 3))
    env.run("daily_check", "error", ist(TUE, 20, 0, 30))
    env.send(client, ist(TUE, 20, 3))
    env.run("daily_check", "fallback:model_error", ist(WED, 20, 0, 30))
    env.send(client, ist(WED, 20, 3))

    _both(client, text("daily_check", MODEL_ERROR), "W15: a failed run is passed over")


def test_W15_only_new_causes_are_named(env: Env) -> None:
    client = FakeTelegram()
    env.run("daily_check", "fallback:cap", ist(MON, 20, 0, 30))
    env.send(client, ist(MON, 20, 3))
    client.sends.clear()
    rid = env.run("daily_check", "fallback:cap,filled_by_code", ist(TUE, 20, 0, 30))
    env.link(rid, "daily_check", [SlotSpec(WED, "dinner", "Eli Bowl", filled_by_code=True)],
             ist(TUE, 20, 0, 20))  # fmt: skip

    env.send(client, ist(TUE, 20, 3))

    _both(client, text("daily_check", "code filled Wed dinner"), "W15: only the new cause")


def test_W15_same_cause_on_another_slot_is_new(env: Env) -> None:
    client = FakeTelegram()
    r1 = env.run("daily_check", "fallback:filled_by_code", ist(MON, 20, 0, 30))
    env.link(r1, "daily_check", [SlotSpec(TUE, "lunch", "Kepa Rice", filled_by_code=True)],
             ist(MON, 20, 0, 20))  # fmt: skip
    env.send(client, ist(MON, 20, 3))
    r2 = env.run("daily_check", "fallback:filled_by_code", ist(TUE, 20, 0, 30))
    env.link(r2, "daily_check", [SlotSpec(WED, "lunch", "Lomi Dal", filled_by_code=True)],
             ist(TUE, 20, 0, 20))  # fmt: skip
    env.send(client, ist(TUE, 20, 3))

    assert client.to(K_CHAT) == [
        text("daily_check", "code filled Tue lunch"),
        text("daily_check", "code filled Wed lunch"),
    ], f"W15: a cause is its code, date and slot; got {client.sends}"


def test_W15_previous_run_is_the_same_kind(env: Env) -> None:
    client = FakeTelegram()
    env.run("week_plan", "fallback:cap", ist(SUN_13, 21, 0, 30))
    env.send(client, ist(SUN_13, 21, 3))
    env.run("daily_check", "fallback:cap", ist(MON, 20, 0, 30))
    env.send(client, ist(MON, 20, 3))

    assert client.to(K_CHAT) == [text("week_plan", CAP), text("daily_check", CAP)], (
        f"W15: consecutive means the same job kind; got {client.sends}"
    )


def test_W15_each_bill_auto_apply_run_sends(env: Env) -> None:
    client = FakeTelegram()
    for day in (MON, TUE):
        env.run("bill_auto_apply", "fallback:invalid_bill", ist(day, 11))
        env.send(client, ist(day, 11, 2))

    assert client.to(K_CHAT) == [text("bill_auto_apply", INVALID_BILL_APPLY)] * 2, (
        f"W15: each bill_auto_apply run is a new bill and always sends (6.9); {client.sends}"
    )


def test_W15_daily_check_fallback_at_2300_is_sent_at_0700(env: Env) -> None:
    run_id = env.run("daily_check", "fallback:cap", ist(MON, 23))
    client = FakeTelegram()

    for when in (ist(MON, 23, 0, 30), ist(MON, 23, 45), ist(TUE, 2), ist(TUE, 6, 59, 59)):
        assert env.send(client, when) == 0 and client.sends == [], (
            f"W15: nothing between 22:00 and 07:00 except the week plan; sent at {when}"
        )
        assert run_id not in env.notices(), (
            f"W15: a run waiting for 07:00 has no fallback_notices row yet (6.9); at {when}"
        )

    env.send(client, ist(TUE, 7))

    _both(client, text("daily_check", CAP), "W15: sent at 07:00")
    assert env.notices()[run_id]["sent_at"] is not None


@pytest.mark.parametrize(("check_at", "sends"), [((21, 59), True), ((22, 0), False)])
def test_W15_quiet_hours_start_at_2200(env: Env, check_at: tuple[int, int], sends: bool) -> None:
    env.run("bill_auto_apply", "fallback:invalid_bill", ist(MON, 21, 50))
    client = FakeTelegram()

    env.send(client, ist(MON, *check_at))

    assert bool(client.sends) is sends, (
        f"W15: at {check_at} IST a bill fallback {'sends' if sends else 'waits'}; {client.sends}"
    )


@pytest.mark.parametrize("check_at", [(22, 21), (23, 59)])
def test_W15_week_plan_fallback_is_not_held_by_quiet_hours(
    env: Env, check_at: tuple[int, int]
) -> None:
    env.run("week_plan", "fallback:no_bill", ist(SUN_13, 22, 20))
    client = FakeTelegram()

    env.send(client, ist(SUN_13, *check_at))

    _both(client, text("week_plan", NO_BILL), "W15: the 9 PM week plan's fallback")


def test_W15_run_older_than_24_hours_is_decided_quiet(env: Env) -> None:
    run_id = env.run("daily_check", "fallback:cap", ist(MON, 20))
    client = FakeTelegram()

    env.send(client, ist(TUE, 20, 2))

    assert client.sends == [], f"W15: yesterday's news is never sent; got {client.sends}"
    notice = env.notices().get(run_id)
    assert notice is not None and notice["sent_at"] is None, (
        f"W15: a run over 24 h old is decided quiet (6.9 Too old); got {notice}"
    )


def test_W15_fourth_unprompted_message_in_a_week_alerts_kirushanth(env: Env) -> None:
    alerts = env.alerts
    assert getattr(alerts, "PUSH_BUDGET", None) == 3, "W15: alerts.PUSH_BUDGET = 3 (11.2)"
    client = FakeTelegram()
    for n, day in enumerate((MON, TUE, WED, THU), start=1):
        env.run("bill_auto_apply", "fallback:invalid_bill", ist(day, 11))
        env.send(client, ist(day, 11, 2))
        open_row = env.alert_row("push_budget")
        if n < 4:
            assert open_row is None, f"W15: {n} messages in 7 days is within the budget"

    assert len(client.to(K_CHAT)) == 4 and len(client.to(W_CHAT)) == 4, (
        f"W15: the fourth message itself is still sent (6.9); got {client.sends}"
    )
    row = env.alert_row("push_budget")
    assert row is not None and row["cleared_at"] is None, (
        "W15: the fourth unprompted message in 7 days raises push_budget at once (6.9)"
    )
    assert row["message"] == PUSH_BUDGET_MESSAGE, f"W15: alert text (6.9); got {row['message']!r}"

    ops = FakeTelegram()
    env.send_alerts(ops, ist(THU, 11, 15))
    assert _budget_sends(ops) == [(K_CHAT, f"Alert: {PUSH_BUDGET_MESSAGE}")], (
        f"W15: push_budget is an ops alert, to Kirushanth only (11.2); got {ops.sends}"
    )


def test_W15_push_budget_counts_fallback_and_alert_pushes(env: Env) -> None:
    for i, kind in enumerate(("fallback", "alert", "fallback", "alert")):
        env.push(kind, ist(MON, 9 + i), "w", run_id=None if kind == "alert" else 1)

    env.evaluate_alerts(ist(MON, 15))

    row = env.alert_row("push_budget")
    assert row is not None and row["cleared_at"] is None, (
        "W15: alerts.evaluate raises push_budget for 4 delivered fallback or alert pushes to "
        "one person in 7 days (11.2)"
    )


@pytest.mark.parametrize(
    "fourth",
    ["undelivered", "older_than_7_days", "told_cook_question", "mirror", "other_person"],
)
def test_W15_push_budget_counts_only_delivered_unprompted_pushes_per_person(
    env: Env, fourth: str
) -> None:
    for h in (9, 10, 11):
        env.push("fallback", ist(MON, h), "k")
    if fourth == "undelivered":
        env.push("fallback", ist(MON, 12), "k", delivered=False)
    elif fourth == "older_than_7_days":
        env.push("fallback", ist(MON, 12) - timedelta(days=7, minutes=5), "k")
    elif fourth == "other_person":
        env.push("fallback", ist(MON, 12), "w")
    else:
        env.push(fourth, ist(MON, 12), "k", run_id=None)
    alerts = env.alerts
    _need(alerts, "push_budget", "PUSH_BUDGET")

    with env.clock.frozen(ist(MON, 15)), env.conn() as conn:
        alerts.push_budget(conn)
    env.evaluate_alerts(ist(MON, 15, 5))

    assert env.alert_row("push_budget") is None, (
        f"W15: three counted pushes plus one {fourth} push is within the budget (prd 5.1 "
        "step 7: not counting the 8 PM question and replies; 11.2)"
    )


def test_W15_push_budget_clears_quietly(env: Env) -> None:
    for h in (9, 10, 11, 12):
        env.push("fallback", ist(MON, h), "k")
    env.evaluate_alerts(ist(MON, 15))
    assert env.alert_row("push_budget") is not None, (
        "W15: 4 delivered fallback pushes in 7 days raise push_budget"
    )
    ops = FakeTelegram()
    env.send_alerts(ops, ist(MON, 15, 1))
    assert _budget_sends(ops) == [(K_CHAT, f"Alert: {PUSH_BUDGET_MESSAGE}")], ops.sends

    env.evaluate_alerts(ist(MON, 15) + timedelta(days=8))

    row = env.alert_row("push_budget")
    assert row is not None and row["cleared_at"] is not None, "W15: cleared after 7 days"
    assert row["notified_clear_at"] is not None, "W15: a quiet clear (11.2)"
    later = FakeTelegram()
    env.send_alerts(later, ist(MON, 15, 5) + timedelta(days=8))
    assert _budget_sends(later) == [], f"W15: no 'Cleared' push_budget message; {later.sends}"
