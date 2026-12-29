"""A1 Alerts (GitHub issue #29, specs/issues.md A1).

Criterion (prd 12):
    A5  for each alert in section 9, its fixture condition sends one bot message to the right
        people; clearing sends one; an open alert is not re-sent.

Interface contract: specs/tech-design.md 11.2 (with prd 9, tech-design 4, 6, 6.1, 7.1, 8.1).
These tests use only the names it lists: `app.alerts.raise_alert`, `clear_alert`,
`open_alerts`, `evaluate`, `check`, `send_pending`; the job `alerts` in `app.jobs.JOBS` (module
in `JOB_MODULES`, run through `jobs.run`, `jobs.load_all`); `jobs.run` raising and clearing
`job_failed:<job>`; `app.llm.LLM` raising `spend_limit` on `SpendLimitReached`; B1's
`app.bot.poller.load_users` for the users map and a fake `TelegramClient`; F5's
`app.clock.frozen`; F2's `app.events.record` for heartbeats; and the tables `alerts`, `meals`,
`days`, `plans`, `dishes`, `capture_runs`, `llm_calls`, `runs` and `events` (tech-design 4).

Every alert kind in the 11.2 table goes through the same path in
`test_A5_alert_raises_sends_once_and_clears_once`: the fixture condition is made true, job
`alerts` runs at a fake time, `send_pending` sends exactly one "Alert: ..." message to each
recipient of the kind's group (job alerts: both users; ops alerts: the admin only), a second
evaluate and send while it is open sends nothing, then the condition is undone (or time moves
on), and one "Cleared: ..." message goes to the same people, once. Further tests pin the
boundaries of each condition and the sending rules (cleared before sent, failed sends, no
admin, bot_push events, nothing private in a log).

Test-author choices where the contract is open (stated so a reviewer can check them):
- Database: built by booting the F1 app (`app.main.app` with LADLE_DB_PATH on a temp file), as
  the B1 and F3 acceptance tests do. TELEGRAM_BOT_TOKEN and BOT_USERS are unset, so the app
  starts neither the poller nor the alerts loop.
- Baseline: every Mon to Sat date from 30 Nov 2026 to 9 Jan 2027 has a lunch and a dinner main
  (`position = 0`), and there are no heartbeats, model calls or capture runs, so no alert holds.
  Each case changes one thing, and the test asserts the exact set of open kinds and messages,
  so a spurious alert fails it too. The plan row is dated after every time used, so M3's
  `kitchen_never` (11.2: a plan 24 hours old and no heartbeat ever, issue #137) never holds.
- Model spend (cost, bot loop, spend limit) is written by F3's real `LLM` with a fake client
  under `clock.frozen`, so `llm_calls.created_at` has whatever format F3 writes. As in the F3
  tests, a synthetic prompt file `zz_a5_acceptance_<hex>.md` is written to `app/prompts` for
  the test and removed afterwards. Costs avoid the exact 50%/80% lines (float rounding).
- `capture_runs` has no writer before C1, so the tests insert rows directly with `started_at`
  as ISO 8601 UTC with milliseconds and offset (`2026-12-12T04:30:00.000+00:00`, the form
  F2 and F3 write `server_ts` and `created_at` in) and `outcome` `ok` for a run that is not
  `login_needed`.
- `open_alerts` rows are read by key (`row["kind"]`) or attribute (`row.kind`); the contract
  does not fix the row type.
- bot_push event fields are read from the event's `payload` JSON column (F2's storage).
- Boundaries exactly on "2 hours" and on the cost lines are not tested; minutes either side are.
- Not checked here (stated in the PR): the alerts loop that `app.main` starts beside the poller
  (it needs the bot secrets and real time); that a `JobBusy` raises no alert (it needs two
  runs of one job at once; the rule is one line in `jobs.run`); the B4 bot-loop guard and the
  /admin reply (B4).

Every Telegram call goes to a fake client; every model call to a fake model client. No
network (the H7 plugin would fail the run). IDs, labels and texts are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import sqlite3
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (B1's format, tech-design 8.1): K is the admin, W is not.
K_USER, K_CHAT = 7_100_000_011, 7_100_000_011
W_USER, W_CHAT = 7_100_000_012, 7_200_000_012
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)
NO_ADMIN_RAW = json.dumps(
    [{"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True}]
)
JOB_CHATS = frozenset({K_CHAT, W_CHAT})
OPS_CHATS = frozenset({K_CHAT})
ROLE_OF_CHAT = {K_CHAT: "k", W_CHAT: "w"}

PLAN_FROM, PLAN_TO = date(2026, 11, 30), date(2027, 1, 9)
SLOTS = ("lunch", "dinner")
PROMPT_TEXT = "You are a synthetic A5 test prompt.\n"
LEAK_MARKER = "a5-marker-must-not-leave-the-job"

OUT_PRICE = 10.0 / 1_000_000  # Sonnet 5.5 output, tech-design 7.1


def ist(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=IST)


def _utc_iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- fakes


@dataclass
class FakeTelegram:
    """Fake TelegramClient (tech-design 8.1): records sends; can fail for chosen chats."""

    fail_chats: set[int] = field(default_factory=set)
    sends: list[tuple[int, str]] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        if chat_id in self.fail_chats:
            self.failed.append((chat_id, text))
            raise RuntimeError("synthetic telegram failure")
        self.sends.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        raise AssertionError("A5: alerts must not answer callbacks")

    def take(self) -> list[tuple[int, str]]:
        out, self.sends = self.sends, []
        return out


class FakeAPIError(Exception):
    """Stands in for an SDK error: classified by `status_code` and message (tech-design 7.1)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _message(output_tokens: int) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=[SimpleNamespace(type="text", text="ok")],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=SimpleNamespace(
            input_tokens=0,
            output_tokens=output_tokens,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class FakeMessages:
    def __init__(self) -> None:
        self.next: list[Any] = []

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=0)

    def create(self, **request: Any) -> Any:
        if not self.next:
            raise AssertionError("A5 test: the fake model got an unplanned call")
        outcome = self.next.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeModel:
    def __init__(self) -> None:
        self.messages = FakeMessages()


# --------------------------------------------------------------------------- env


def _app_dir() -> Path:
    spec = importlib.util.find_spec("app")
    if spec is None or not spec.submodule_search_locations:
        pytest.fail("A5: the `app` package cannot be found")
    return Path(next(iter(spec.submodule_search_locations)))


@pytest.fixture
def prompt_name() -> Iterator[str]:
    folder = _app_dir() / "prompts"
    made_folder = not folder.exists()
    folder.mkdir(exist_ok=True)
    name = f"zz_a5_acceptance_{uuid.uuid4().hex}"
    path = folder / f"{name}.md"
    try:
        path.write_text(PROMPT_TEXT, encoding="utf-8")
        yield name
    finally:
        path.unlink(missing_ok=True)
        if made_folder and folder.exists() and not any(folder.iterdir()):
            folder.rmdir()


def _import(name: str, what: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"A5: cannot import {name} ({what}): {exc!r}")


@dataclass
class Env:
    db_path: Path
    prompt: str
    monkeypatch: pytest.MonkeyPatch
    _model: FakeModel | None = None
    _llm: Any = None

    # modules, imported when first used so a missing module fails with its own reason
    @property
    def clock(self) -> ModuleType:
        return _import("app.clock", "the fake clock, F5")

    @property
    def jobs(self) -> ModuleType:
        return _import("app.jobs", "the job registry, F5")

    @property
    def alerts(self) -> ModuleType:
        return _import("app.alerts", "alerts, tech-design 11.2")

    @property
    def events(self) -> ModuleType:
        return _import("app.events", "the event store, F2")

    @property
    def llm_mod(self) -> ModuleType:
        return _import("app.llm", "model calls, F3")

    def users(self, raw: str = BOT_USERS_RAW) -> Any:
        return _import("app.bot.poller", "B1 users").load_users(raw)

    def at(self, when: datetime) -> AbstractContextManager[Any]:
        frozen: AbstractContextManager[Any] = self.clock.frozen(when)
        return frozen

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    # --- the alerts job and sending

    def evaluate(self, when: datetime) -> None:
        jobs = self.jobs
        self.alerts  # noqa: B018 (import it so it can register its job)
        jobs.load_all()
        assert "alerts" in jobs.JOBS, "A5: job `alerts` is not in jobs.JOBS (tech-design 11.2)"
        with self.at(when):
            jobs.run("alerts", self.db_path)

    def send(self, client: FakeTelegram, when: datetime, users_raw: str = BOT_USERS_RAW) -> int:
        alerts = self.alerts
        users = self.users(users_raw)
        with self.at(when):
            sent: int = asyncio.run(alerts.send_pending(self.db_path, client, users))
        return sent

    def open_kinds(self) -> set[str]:
        with self.conn() as conn:
            return {r[0] for r in conn.execute("SELECT kind FROM alerts WHERE cleared_at IS NULL")}

    def alert_rows(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM alerts ORDER BY id")]

    def push_events(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute("SELECT * FROM events WHERE type = 'bot_push'")]
        for row in rows:
            payload = row.get("payload")
            row["payload"] = json.loads(payload) if isinstance(payload, str) else (payload or {})
        return rows

    # --- fixture writers

    def plan_meal(self, day: date, slot: str) -> None:
        with self.conn() as conn:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, status)"
                " VALUES (?, ?, 0, 1, 1, 'planned')",
                (day.isoformat(), slot),
            )

    def skip_day(self, day: date) -> None:
        with self.conn() as conn:
            conn.execute(
                "INSERT INTO days (date, skipped_reason) VALUES (?, 'away')", (day.isoformat(),)
            )

    def heartbeat(self, when: datetime, cache_age_s: int = 60) -> None:
        raw = {
            "event_id": str(uuid.uuid4()),
            "type": "heartbeat",
            "device_role": "kitchen",
            "app_version": "0.0.0-test",
            "device_ts": when.isoformat(),
            "device_id": "kitchen-test-1",
            "payload": {"cache_age_s": cache_age_s, "online": True},
        }
        events = self.events
        with self.at(when), self.conn() as conn:
            events.record(conn, raw)

    def capture_run(
        self, label: str, when: datetime, outcome: str = "ok", seen: int = 2, saved: int = 2
    ) -> None:
        with self.conn() as conn:
            conn.execute(
                "INSERT INTO capture_runs (account_label, started_at, steps, orders_seen,"
                " orders_saved, cost_usd, outcome, screenshots_path)"
                " VALUES (?, ?, 5, ?, ?, 0.1, ?, NULL)",
                (label, _utc_iso(when), seen, saved, outcome),
            )

    def llm(self) -> Any:
        if self._llm is None:
            self._model = FakeModel()
            self._llm = self.llm_mod.LLM(self.db_path, self._model)
        return self._llm

    def model_call(
        self,
        when: datetime,
        *,
        purpose: str = "extraction",
        cost_usd: float = 0.001,
        run_kind: str = "test",
        outcome: Any = None,
    ) -> Any:
        llm = self.llm()
        assert self._model is not None
        tokens = round(cost_usd / OUT_PRICE)
        self._model.messages.next.append(_message(tokens) if outcome is None else outcome)
        with self.at(when):
            run_id = (
                llm.start_run("test", cap_usd=50.0)
                if run_kind == "test"
                else llm.start_run(run_kind)
            )
            return llm.call(
                purpose=purpose,
                run_id=run_id,
                prompt=self.prompt,
                messages=[{"role": "user", "content": "synthetic test message"}],
            )

    def set_job(self, name: str, fn: Callable[[Path], None]) -> None:
        self.monkeypatch.setitem(self.jobs.JOBS, name, fn)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt_name: str) -> Env:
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
            pass  # startup applies every migration (F2, F3, F4 tables)
    except ImportError as exc:
        pytest.fail(f"A5: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    e = Env(db_path, prompt_name, monkeypatch)
    _baseline(e)
    return e


def _baseline(env: Env) -> None:
    """One dish, one plan, and a lunch and dinner main on every Mon to Sat in range."""
    with env.conn() as conn:
        conn.execute(
            "INSERT INTO dishes (id, name_en, name_ta, slots, main_items, side)"
            " VALUES (1, 'Dish 1', 'Dish 1 ta', '[\"lunch\", \"dinner\"]', '[\"tomato\"]', 0)"
        )
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs)"
            # Dated after every time used here: a plan over 24 hours old with no heartbeat is
            # M3's `kitchen_never` alert, which is not what these cases are about.
            " VALUES (1, '2027-02-01T15:30:00+00:00', 'week_plan', '{}')"
        )
        day = PLAN_FROM
        rows = []
        while day <= PLAN_TO:
            if day.weekday() != 6:  # no Sunday meals (prd 1)
                rows += [(day.isoformat(), slot) for slot in SLOTS]
            day += timedelta(days=1)
        conn.executemany(
            "INSERT INTO meals (date, slot, position, dish_id, plan_version, status)"
            " VALUES (?, ?, 0, 1, 1, 'planned')",
            rows,
        )


def _unplan(env: Env, day: date, slot: str) -> None:
    """Move the main of (day, slot) out of position 0 (a side), so the slot has no main."""
    with env.conn() as conn:
        cur = conn.execute(
            "UPDATE meals SET position = 1 WHERE date = ? AND slot = ? AND position = 0",
            (day.isoformat(), slot),
        )
        assert cur.rowcount == 1, f"A5 fixture: no main to unplan on {day} {slot}"


def _replan(env: Env, day: date, slot: str) -> None:
    env.plan_meal(day, slot)


def _texts(sends: list[tuple[int, str]]) -> Counter[tuple[int, str]]:
    return Counter(sends)


def _kind_of(row: Any) -> str:
    try:
        return str(row["kind"])
    except (TypeError, KeyError, IndexError):
        return str(row.kind)


# --------------------------------------------------------------------------- the cases

# Mon 14 Dec 2026 to Sat 19 Dec 2026 is the main test week; 13 Dec is a Sunday.
SUN, MON, WED, THU = date(2026, 12, 13), date(2026, 12, 14), date(2026, 12, 16), date(2026, 12, 17)


@dataclass
class Case:
    kinds: frozenset[str]
    chats: frozenset[int]
    raise_at: datetime
    clear_at: datetime
    setup: Callable[[Env], None] = lambda env: None
    fix: Callable[[Env], None] = lambda env: None
    quiet_at: datetime | None = None  # condition set up, but not yet due: nothing raised


def _fail_job(env: Env, at: datetime) -> None:
    def boom(db_path: Path) -> None:
        raise ValueError(LEAK_MARKER)

    env.set_job("a5_probe", boom)
    with env.at(at), pytest.raises(ValueError):
        env.jobs.run("a5_probe", env.db_path)


def _ok_job(env: Env, at: datetime) -> None:
    env.set_job("a5_probe", lambda db_path: None)
    with env.at(at):
        env.jobs.run("a5_probe", env.db_path)


def _spend_limit(env: Env, at: datetime) -> None:
    llm_mod = env.llm_mod
    error = FakeAPIError(402, "Spend limit reached for this organization")
    with pytest.raises(llm_mod.SpendLimitReached):
        env.model_call(at, purpose="bot_intent", outcome=error)


def _bot_loop(env: Env, at: datetime, calls: int, run_kind: str = "bot_message") -> None:
    for _ in range(calls):
        env.model_call(at, purpose="bot_intent", cost_usd=0.001, run_kind=run_kind)


def _notes_spend(env: Env) -> None:
    env.model_call(ist(2026, 12, 6, 9, 0), purpose="note_parse", cost_usd=0.25)
    env.model_call(ist(2026, 12, 6, 9, 5), purpose="normalization", cost_usd=0.25)


def _login_needed(env: Env) -> None:
    env.capture_run("quick-a", ist(2026, 12, 10, 10, 0))
    env.capture_run("quick-a", ist(2026, 12, 12, 10, 0), outcome="login_needed", seen=0, saved=0)


CASES: dict[str, Case] = {
    "job_failed": Case(
        kinds=frozenset({"job_failed:a5_probe"}),
        chats=JOB_CHATS,
        setup=lambda env: _fail_job(env, ist(2026, 12, 16, 11, 0)),
        raise_at=ist(2026, 12, 16, 11, 1),
        fix=lambda env: _ok_job(env, ist(2026, 12, 16, 11, 20)),
        clear_at=ist(2026, 12, 16, 11, 21),
    ),
    "no_plan": Case(
        kinds=frozenset({"no_plan"}),
        chats=JOB_CHATS,
        setup=lambda env: _unplan(env, THU, "lunch"),
        quiet_at=ist(2026, 12, 13, 21, 29),
        raise_at=ist(2026, 12, 13, 21, 30),
        fix=lambda env: _replan(env, THU, "lunch"),
        clear_at=ist(2026, 12, 13, 21, 45),
    ),
    "no_plan_today": Case(
        kinds=frozenset({"no_plan_today"}),
        chats=JOB_CHATS,
        setup=lambda env: _unplan(env, WED, "dinner"),
        quiet_at=ist(2026, 12, 16, 6, 59),
        raise_at=ist(2026, 12, 16, 7, 0),
        fix=lambda env: _replan(env, WED, "dinner"),
        clear_at=ist(2026, 12, 16, 7, 15),
    ),
    "kitchen_offline": Case(
        kinds=frozenset({"kitchen_offline"}),
        chats=OPS_CHATS,
        setup=lambda env: env.heartbeat(ist(2026, 12, 16, 8, 30)),
        quiet_at=ist(2026, 12, 16, 10, 29),
        raise_at=ist(2026, 12, 16, 10, 31),
        fix=lambda env: env.heartbeat(ist(2026, 12, 16, 10, 40)),
        clear_at=ist(2026, 12, 16, 10, 45),
    ),
    "kitchen_stale": Case(
        kinds=frozenset({"kitchen_stale"}),
        chats=OPS_CHATS,
        setup=lambda env: env.heartbeat(ist(2026, 12, 16, 11, 0), cache_age_s=129_601),
        raise_at=ist(2026, 12, 16, 11, 5),
        fix=lambda env: env.heartbeat(ist(2026, 12, 16, 11, 20), cache_age_s=129_600),
        clear_at=ist(2026, 12, 16, 11, 25),
    ),
    "cost_50": Case(
        kinds=frozenset({"cost_50"}),
        chats=OPS_CHATS,
        setup=lambda env: env.model_call(ist(2026, 12, 5, 10, 0), cost_usd=7.01),
        raise_at=ist(2026, 12, 5, 10, 15),
        clear_at=ist(2027, 1, 1, 0, 15),  # a new IST month (still 31 Dec in UTC)
    ),
    "cost_80": Case(
        kinds=frozenset({"cost_50", "cost_80"}),
        chats=OPS_CHATS,
        setup=lambda env: env.model_call(ist(2026, 12, 5, 10, 0), cost_usd=11.21),
        raise_at=ist(2026, 12, 5, 10, 15),
        clear_at=ist(2027, 1, 1, 0, 15),
    ),
    "cost_purpose_week_plan": Case(
        # day 7: 2 x $0.30 x 7/31 = $0.135 < $0.25; day 14: $0.271 >= $0.25
        kinds=frozenset({"cost_purpose:week_plan"}),
        chats=OPS_CHATS,
        setup=lambda env: env.model_call(
            ist(2026, 12, 6, 9, 0), purpose="week_plan", cost_usd=0.25
        ),
        quiet_at=ist(2026, 12, 6, 23, 59),  # before day 7: not checked
        raise_at=ist(2026, 12, 7, 0, 5),
        clear_at=ist(2026, 12, 14, 0, 5),
    ),
    "cost_purpose_notes_group": Case(
        # note_parse + normalization are one group: $0.50 against 2 x $0.60 x 7/31 = $0.271,
        # though each purpose alone ($0.25) is under that line; day 14: $0.542 >= $0.50
        kinds=frozenset({"cost_purpose:notes"}),
        chats=OPS_CHATS,
        setup=lambda env: _notes_spend(env),
        raise_at=ist(2026, 12, 7, 0, 5),
        clear_at=ist(2026, 12, 14, 0, 5),
    ),
    "spend_limit": Case(
        kinds=frozenset({"spend_limit"}),
        chats=OPS_CHATS,
        setup=lambda env: _spend_limit(env, ist(2026, 12, 16, 11, 0)),
        raise_at=ist(2026, 12, 16, 11, 5),
        fix=lambda env: env.model_call(ist(2026, 12, 16, 11, 10), purpose="bot_intent"),
        clear_at=ist(2026, 12, 16, 11, 15),
    ),
    "bot_loop": Case(
        kinds=frozenset({"bot_loop"}),
        chats=OPS_CHATS,
        setup=lambda env: _bot_loop(env, ist(2026, 12, 16, 12, 0), 51),
        raise_at=ist(2026, 12, 16, 12, 55),
        clear_at=ist(2026, 12, 16, 13, 1),  # the 51 calls are now over 60 minutes old
    ),
    "login_needed": Case(
        kinds=frozenset({"login_needed:quick-a"}),
        chats=OPS_CHATS,
        setup=lambda env: _login_needed(env),
        raise_at=ist(2026, 12, 12, 10, 15),
        fix=lambda env: env.capture_run("quick-a", ist(2026, 12, 12, 11, 0)),
        clear_at=ist(2026, 12, 12, 11, 15),
    ),
    "capture_gap": Case(
        kinds=frozenset({"capture_gap:quick-a"}),
        chats=OPS_CHATS,
        setup=lambda env: env.capture_run("quick-a", ist(2026, 12, 12, 10, 0), seen=5, saved=4),
        raise_at=ist(2026, 12, 12, 10, 15),
        fix=lambda env: env.capture_run("quick-a", ist(2026, 12, 12, 11, 0), seen=3, saved=3),
        clear_at=ist(2026, 12, 12, 11, 15),
    ),
    "capture_missing": Case(
        # The only run is Thu 3 Dec; on Mon 14 Dec 09:00 none started in the 7 days before.
        kinds=frozenset({"capture_missing"}),
        chats=OPS_CHATS,
        setup=lambda env: env.capture_run("quick-a", ist(2026, 12, 3, 10, 0)),
        quiet_at=ist(2026, 12, 14, 8, 59),
        raise_at=ist(2026, 12, 14, 9, 0),
        fix=lambda env: env.capture_run("quick-a", ist(2026, 12, 14, 10, 0)),
        clear_at=ist(2026, 12, 14, 10, 15),
    ),
}


def _expected(kinds: frozenset[str], chats: frozenset[int]) -> int:
    return len(kinds) * len(chats)


@pytest.mark.parametrize("name", sorted(CASES))
def test_A5_alert_raises_sends_once_and_clears_once(env: Env, name: str) -> None:
    case = CASES[name]
    client = FakeTelegram()

    # Nothing holds in the baseline, at the very time the case will raise.
    env.evaluate(case.raise_at)
    assert env.open_kinds() == set(), f"A5 {name}: baseline raised {env.open_kinds()}"

    case.setup(env)
    if case.quiet_at is not None:
        env.evaluate(case.quiet_at)
        assert env.open_kinds() == set(), (
            f"A5 {name}: raised at {case.quiet_at.isoformat()}, before the condition is due"
        )

    # Raise: one message to each recipient of the kind's group.
    env.evaluate(case.raise_at)
    assert env.open_kinds() == set(case.kinds), (
        f"A5 {name}: open alerts {sorted(env.open_kinds())}, expected {sorted(case.kinds)}"
    )
    sent = env.send(client, case.raise_at)
    raised = client.take()
    assert len(raised) == _expected(case.kinds, case.chats), (
        f"A5 {name}: {len(raised)} messages on raise, expected one per recipient per kind"
    )
    assert {chat for chat, _ in raised} == set(case.chats), (
        f"A5 {name}: raise went to the wrong people (job alerts: both users; ops: admin only)"
    )
    assert all(text.startswith("Alert: ") for _, text in raised), raised
    per_chat = Counter(chat for chat, _ in raised)
    assert set(per_chat.values()) == {len(case.kinds)}, f"A5 {name}: uneven sends {per_chat}"
    assert sent == len(raised), f"A5 {name}: send_pending returned {sent}, sent {len(raised)}"

    # Open: never re-sent, never a second row.
    rows_before = len(env.alert_rows())
    for later in (case.raise_at + timedelta(minutes=1), case.raise_at + timedelta(minutes=2)):
        env.evaluate(later)
        assert env.send(client, later) == 0
    assert client.take() == [], f"A5 {name}: an open alert was sent again"
    assert len(env.alert_rows()) == rows_before, f"A5 {name}: an open alert got a second row"
    assert env.open_kinds() == set(case.kinds)

    # Clear: one message to the same people, with the same message after "Cleared: ".
    case.fix(env)
    env.evaluate(case.clear_at)
    assert env.open_kinds() == set(), f"A5 {name}: still open after the fix: {env.open_kinds()}"
    sent = env.send(client, case.clear_at)
    cleared = client.take()
    assert sent == len(cleared) == len(raised), (
        f"A5 {name}: {len(cleared)} messages on clear, expected {len(raised)}"
    )
    assert sorted((c, "Cleared: " + t.removeprefix("Alert: ")) for c, t in raised) == sorted(
        cleared
    ), f"A5 {name}: clear messages do not match the raise messages: {cleared}"

    # Cleared: nothing more.
    env.evaluate(case.clear_at + timedelta(minutes=1))
    assert env.send(client, case.clear_at + timedelta(minutes=1)) == 0
    assert client.take() == [], f"A5 {name}: a cleared alert was sent again"

    # One bot_push event per recipient per message (tech-design 11.2).
    pushes = env.push_events()
    assert len(pushes) == 2 * len(raised), (
        f"A5 {name}: {len(pushes)} bot_push events, expected {2 * len(raised)}"
    )
    for event in pushes:
        payload = event["payload"]
        assert payload.get("kind") == "alert", payload
        assert payload.get("delivered") is True, payload
        assert payload.get("job_run_id") is None, payload
        assert event["device_role"] == "system", event["device_role"]
    roles = Counter(e["payload"].get("user_role") for e in pushes)
    want = Counter(ROLE_OF_CHAT[c] for c, _ in raised + cleared)
    assert roles == want, f"A5 {name}: bot_push user_role {dict(roles)}, expected {dict(want)}"


# --------------------------------------------------------------------------- condition edges


def test_A5_no_plan_counts_skipped_days_as_done(env: Env) -> None:
    _unplan(env, THU, "lunch")
    _unplan(env, THU, "dinner")
    env.skip_day(THU)
    env.evaluate(ist(2026, 12, 13, 21, 30))
    assert env.open_kinds() == set(), "A5: a skipped day is not 'unplanned' (11.2 no_plan)"


def test_A5_no_plan_ignores_today_and_needs_both_slots(env: Env) -> None:
    # Wed 16 Dec 10:00: Thu to Sat are checked, today is not (that is no_plan_today, at 07:00).
    _unplan(env, date(2026, 12, 19), "dinner")
    env.evaluate(ist(2026, 12, 16, 10, 0))
    assert env.open_kinds() == {"no_plan"}, "A5: Saturday's missing dinner must raise no_plan"


def test_A5_no_plan_today_not_on_sunday_or_a_skipped_day(env: Env) -> None:
    env.evaluate(ist(2026, 12, 20, 7, 30))  # Sunday: no meals planned, not a cook day
    assert env.open_kinds() == set(), "A5: Sunday is not a cook day (prd 1)"
    _unplan(env, WED, "lunch")
    env.skip_day(WED)
    env.evaluate(ist(2026, 12, 16, 7, 30))
    assert env.open_kinds() == set(), "A5: a skipped day has no plan to miss"


def test_A5_no_plan_today_clears_when_the_date_is_over(env: Env) -> None:
    _unplan(env, WED, "lunch")
    env.evaluate(ist(2026, 12, 16, 7, 0))
    assert env.open_kinds() == {"no_plan_today"}
    env.evaluate(ist(2026, 12, 17, 0, 5))
    assert env.open_kinds() == set(), "A5: no_plan_today must clear once its date is over"


def test_A5_kitchen_offline_only_inside_the_window_and_after_a_first_heartbeat(env: Env) -> None:
    env.evaluate(ist(2026, 12, 16, 12, 0))
    assert env.open_kinds() == set(), "A5: no heartbeat ever (not set up yet) is not offline"
    env.heartbeat(ist(2026, 12, 16, 7, 0))
    env.evaluate(ist(2026, 12, 16, 9, 59))
    assert env.open_kinds() == set(), "A5: before 10:00 the overnight gap does not count"
    env.heartbeat(ist(2026, 12, 16, 18, 30))
    env.evaluate(ist(2026, 12, 16, 21, 30))
    assert env.open_kinds() == set(), "A5: after 21:00 there is no offline alert"
    env.evaluate(ist(2026, 12, 17, 10, 1))
    assert env.open_kinds() == {"kitchen_offline"}, "A5: 10:01 with no heartbeat since 18:30"


def test_A5_kitchen_stale_reads_only_the_newest_heartbeat(env: Env) -> None:
    env.heartbeat(ist(2026, 12, 16, 11, 0), cache_age_s=500_000)
    env.heartbeat(ist(2026, 12, 16, 11, 10), cache_age_s=129_600)  # exactly 36 h: not over
    env.evaluate(ist(2026, 12, 16, 11, 15))
    assert env.open_kinds() == set(), "A5: the newest heartbeat's cache is 36 h, not over"


def test_A5_cost_under_half_raises_nothing(env: Env) -> None:
    env.model_call(ist(2026, 12, 5, 10, 0), cost_usd=6.99)
    env.evaluate(ist(2026, 12, 5, 10, 15))
    assert env.open_kinds() == set(), "A5: $6.99 is under 50% of the $14 cap"


def test_A5_bot_loop_needs_more_than_50_calls_from_bot_runs(env: Env) -> None:
    _bot_loop(env, ist(2026, 12, 16, 12, 0), 50)
    _bot_loop(env, ist(2026, 12, 16, 12, 0), 5, run_kind="test")  # not a bot_message run
    env.evaluate(ist(2026, 12, 16, 12, 30))
    assert env.open_kinds() == set(), "A5: 50 bot calls in an hour is not a loop"
    _bot_loop(env, ist(2026, 12, 16, 12, 10), 1)
    env.evaluate(ist(2026, 12, 16, 12, 30))
    assert env.open_kinds() == {"bot_loop"}, "A5: the 51st bot call in an hour is a loop"


def test_A5_capture_alerts_follow_the_newest_run_per_account(env: Env) -> None:
    # Newest by started_at, not by insert order: the older login_needed row is inserted last.
    env.capture_run("quick-a", ist(2026, 12, 12, 10, 0))
    env.capture_run("quick-a", ist(2026, 12, 11, 10, 0), outcome="login_needed", seen=0, saved=0)
    env.capture_run("quick-b", ist(2026, 12, 12, 9, 0), outcome="login_needed", seen=0, saved=0)
    env.capture_run("quick-b", ist(2026, 12, 11, 9, 0), seen=4, saved=1)
    env.evaluate(ist(2026, 12, 12, 10, 30))
    assert env.open_kinds() == {"login_needed:quick-b"}, (
        f"A5: open {sorted(env.open_kinds())}; only quick-b's newest run needs a login"
    )


def test_A5_capture_missing_needs_capture_to_be_in_use(env: Env) -> None:
    env.evaluate(ist(2026, 12, 14, 9, 30))
    assert env.open_kinds() == set(), "A5: no capture run ever means capture is not gated in"


# --------------------------------------------------------------------------- job failures


def test_A5_job_failure_alert_names_job_and_error_type_only(env: Env) -> None:
    def boom(db_path: Path) -> None:
        raise KeyError(LEAK_MARKER)

    env.set_job("a5_probe", boom)
    with env.at(ist(2026, 12, 16, 11, 0)), pytest.raises(KeyError) as info:
        env.jobs.run("a5_probe", env.db_path)
    assert LEAK_MARKER in str(info.value), "A5: jobs.run must re-raise the job's own exception"
    rows = env.alert_rows()
    assert [r["kind"] for r in rows] == ["job_failed:a5_probe"], rows
    message = rows[0]["message"]
    assert "a5_probe" in message and "KeyError" in message, message
    assert LEAK_MARKER not in message, "A5: the exception text must not reach the alert"
    client = FakeTelegram()
    env.send(client, ist(2026, 12, 16, 11, 5))
    assert all(LEAK_MARKER not in text for _, text in client.sends)


# --------------------------------------------------------------------------- sending rules


def _raise(env: Env, kind: str, message: str, at: datetime) -> bool:
    alerts = env.alerts
    with env.at(at), env.conn() as conn:
        result: bool = alerts.raise_alert(conn, kind, message)
    return result


def _clear(env: Env, kind: str, at: datetime) -> bool:
    alerts = env.alerts
    with env.at(at), env.conn() as conn:
        result: bool = alerts.clear_alert(conn, kind)
    return result


def test_A5_raise_and_clear_are_once_per_open_alert(env: Env) -> None:
    at = ist(2026, 12, 16, 11, 0)
    assert _raise(env, "kitchen_stale", "Kitchen screen data is old", at) is True
    assert _raise(env, "kitchen_stale", "Kitchen screen data is old", at) is False
    assert len(env.alert_rows()) == 1
    assert _clear(env, "kitchen_stale", at) is True
    assert _clear(env, "kitchen_stale", at) is False
    assert _raise(env, "kitchen_stale", "Kitchen screen data is old", at) is True
    assert len(env.alert_rows()) == 2, "A5: a raise after a clear is a new alert"


def test_A5_raise_alert_does_not_commit(env: Env) -> None:
    alerts = env.alerts
    with env.at(ist(2026, 12, 16, 11, 0)):
        conn = env.conn()
        try:
            alerts.raise_alert(conn, "kitchen_stale", "Kitchen screen data is old")
            conn.rollback()
        finally:
            conn.close()
    assert env.alert_rows() == [], "A5: raise_alert must leave the commit to its caller"


def test_A5_open_alerts_oldest_first_and_sent_in_that_order(env: Env) -> None:
    _raise(env, "kitchen_stale", "Kitchen screen data is old", ist(2026, 12, 16, 11, 0))
    _raise(env, "no_plan_today", "No plan for today", ist(2026, 12, 16, 11, 5))
    with env.conn() as conn:
        kinds = [_kind_of(r) for r in env.alerts.open_alerts(conn)]
    assert kinds == ["kitchen_stale", "no_plan_today"], kinds
    client = FakeTelegram()
    env.send(client, ist(2026, 12, 16, 11, 10))
    k_texts = [t for c, t in client.sends if c == K_CHAT]
    assert k_texts == ["Alert: Kitchen screen data is old", "Alert: No plan for today"], k_texts


def test_A5_alert_cleared_before_it_was_sent_sends_nothing(env: Env) -> None:
    _raise(env, "no_plan_today", "No plan for today", ist(2026, 12, 16, 7, 0))
    _clear(env, "no_plan_today", ist(2026, 12, 16, 7, 5))
    client = FakeTelegram()
    assert env.send(client, ist(2026, 12, 16, 7, 10)) == 0
    assert client.sends == [] and client.failed == []
    assert env.push_events() == [], "A5: an alert never sent gets no event"


def test_A5_all_sends_failed_marks_nothing_and_retries(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _raise(env, "no_plan_today", "No plan for today", ist(2026, 12, 16, 7, 0))
    client = FakeTelegram(fail_chats={K_CHAT, W_CHAT})
    assert env.send(client, ist(2026, 12, 16, 7, 1)) == 0
    assert env.alert_rows()[0]["notified_raise_at"] is None, "A5: nothing was delivered"
    assert env.push_events() == [], "A5: an all-failed send writes no event"
    log = caplog.text
    for secret in (str(K_CHAT), str(W_CHAT), "No plan for today"):
        assert secret not in log, "A5: a chat ID or message text reached the log"

    client.fail_chats.clear()
    assert env.send(client, ist(2026, 12, 16, 7, 16)) == 2, "A5: the alert must be retried"
    assert sorted(c for c, _ in client.sends) == sorted(JOB_CHATS)
    assert env.alert_rows()[0]["notified_raise_at"] is not None


def test_A5_partly_failed_send_is_not_retried_and_logged_as_undelivered(env: Env) -> None:
    _raise(env, "no_plan_today", "No plan for today", ist(2026, 12, 16, 7, 0))
    client = FakeTelegram(fail_chats={W_CHAT})
    assert env.send(client, ist(2026, 12, 16, 7, 1)) == 1
    assert client.sends == [(K_CHAT, "Alert: No plan for today")]
    pushes = env.push_events()
    delivered = {e["payload"].get("user_role"): e["payload"].get("delivered") for e in pushes}
    assert delivered == {"k": True, "w": False}, delivered

    client.fail_chats.clear()
    assert env.send(client, ist(2026, 12, 16, 7, 16)) == 0
    assert client.sends == [(K_CHAT, "Alert: No plan for today")], "A5: no retry after a partial"
    assert len(env.push_events()) == 2


def test_A5_ops_alert_with_no_admin_is_marked_sent_silently(env: Env) -> None:
    _raise(env, "kitchen_stale", "Kitchen screen data is old", ist(2026, 12, 16, 11, 0))
    client = FakeTelegram()
    assert env.send(client, ist(2026, 12, 16, 11, 1), users_raw=NO_ADMIN_RAW) == 0
    assert client.sends == [] and client.failed == [], "A5: an ops alert goes to the admin only"
    assert env.alert_rows()[0]["notified_raise_at"] is not None
    assert env.push_events() == []


def test_A5_alert_rows_and_events_hold_no_ids(env: Env) -> None:
    _raise(env, "no_plan_today", "No plan for today", ist(2026, 12, 16, 7, 0))
    env.send(FakeTelegram(), ist(2026, 12, 16, 7, 1))
    with env.conn() as conn:
        dump = "\n".join(conn.iterdump())
    for value in (K_USER, K_CHAT, W_USER, W_CHAT):
        assert str(value) not in dump, "A5: a Telegram ID was stored (prd 8.6)"


def test_A5_alerts_job_is_registered(env: Env) -> None:
    jobs = env.jobs
    assert "app.alerts" in jobs.JOB_MODULES, "A5: app.alerts must be listed in jobs.JOB_MODULES"
    jobs.load_all()
    assert "alerts" in jobs.JOBS
    assert jobs.JOBS["alerts"] is env.alerts.check, "A5: job `alerts` must be alerts.check"
