"""B7 Weekly cost line (GitHub issue #38, specs/issues.md B7).

Criterion (specs/issues.md, row B7; prd 4.2 "Weekly cost line"):
    B7  Sunday 21:30 on the fake clock -> one line to Kirushanth whose figures equal the
        llm_calls sums.

The ID is the issue's own: prd 12 has no criterion for the cost line, and prd 12's "B7" (the
mirror line) belongs to issue B3. Tests here are named `test_B7_cost_line_*`.

Interface contract: specs/tech-design.md 7.3 (with the jobs table in 6, 7.1, 8.1, prd 8.1).
These tests use only the names it lists: `app.cost_line.SLOT_TIME`, `latest_slot`, `GROUPS`,
`figures`, `CostFigures`, `render`, `due`, `send_due`, `run_loop`, `CHECK_EVERY_S`;
`app.llm.MONTH_CAP_USD` and F3's `LLM` (with a fake model client) to write `llm_calls`;
B1's `app.bot.poller.load_users` and a fake `TelegramClient`; F5's `app.clock.frozen`; and
the tables `llm_calls`, `runs` and `events` (tech-design 4).

`test_B7_cost_line_sunday_2130_one_line_to_kirushanth_equals_llm_calls_sums` is the criterion
itself. The other tests pin the parts of 7.3 it rests on: the slot and its windows (week,
IST month), the groups, the text, when a line is due (Sunday 21:30 to 22:00, Monday catch-up
07:00 to 22:00), once per slot, failed sends, no admin, the runs row and bot_push events, and
nothing private in a log or event.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Database: built by booting the F1 app (`app.main.app` with LADLE_DB_PATH on a temp file), as
  the A5, B1 and F3 acceptance tests do. TELEGRAM_BOT_TOKEN and BOT_USERS are unset, so the
  app starts no poller, alerts loop or cost-line loop of its own.
- `llm_calls` rows are written by F3's real `LLM` with a fake model client under
  `clock.frozen`, so `created_at` has whatever format F3 writes. Cost is set through output
  tokens ($10/MTok, tech-design 7.1). As in the F3 and A5 tests, a synthetic prompt file
  `zz_b7_acceptance_<hex>.md` is written to `app/prompts` for the test and removed after.
- A purpose in no group: F3 refuses unknown purposes, so the test copies one F3-written row
  (same `created_at`) with `purpose` set to `capture_step` (C1's future purpose, 7.3 "other").
- The expected figures are computed by the test from the `llm_calls` rows (created_at parsed
  as ISO 8601, naive read as UTC), using 7.3's windows; the main case also checks them against
  hand-worked constants so the oracle can't share a mistake with the code.
- Amounts are chosen away from half-cent ties; exact boundaries tested are the ones 7.3 fixes
  (the week starts at slot - 7 days inclusive and ends at the slot exclusive, the month starts
  1st 00:00 IST). "22:00" itself (end of both send windows) is not tested; minutes either side
  are.
- `GROUPS` is read as a mapping of name -> purposes, or a sequence of (name, purposes) pairs.
- `runs.started_at` is parsed as ISO 8601 (naive read as UTC); bot_push fields are read from
  the event's `payload` JSON column (F2's storage) and `device_role` from its column.
- Not checked here (stated in the PR): `run_loop`'s 5-minute timing and its start beside the
  poller in `app.main` (they need real time and the bot secrets; only `CHECK_EVERY_S` and that
  `run_loop` is a coroutine function are checked), and the B4 /admin reply.

- Since M3 (issue #137) the Sunday message carries a Health section under the line: these tests
  compare the message's first block and check only that the section follows it.

Every Telegram call goes to a fake client; every model call to a fake model client. No
network (the H7 plugin would fail the run). IDs and amounts are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import inspect
import json
import logging
import re
import sqlite3
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic allow-list (B1's format, tech-design 8.1): K is the admin (Kirushanth), W is not.
K_USER, K_CHAT = 4_810_001, 4_810_001
W_USER, W_CHAT = 4_810_002, 4_820_002


def _users_raw(k_admin: bool = True, w_admin: bool = False) -> str:
    return json.dumps(
        [
            {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": k_admin,
             "told_cook": False},
            {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": w_admin,
             "told_cook": True},
        ]
    )  # fmt: skip


PROMPT_TEXT = "You are a synthetic B7 test prompt.\n"
LEAK_MARKER = "b7-marker-must-not-reach-a-log"
OUT_PRICE = 10.0 / 1_000_000  # Sonnet 5.5 output, tech-design 7.1
GROUP_NAMES = ("bot", "planner", "intake")
GROUP_MEMBERS = {
    "bot": {"bot_intent", "swap_preference", "note_parse"},
    "planner": {"week_plan", "daily_check"},
    "intake": {"extraction", "normalization"},
}
OTHER_PURPOSE = "capture_step"
AMOUNT = re.compile(r"\$(\d+(?:\.\d+)?)")


def ist(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=IST)


# Sundays 21:30 IST used as slots.
SLOT_13 = ist(2026, 12, 13, 21, 30)
SLOT_20 = ist(2026, 12, 20, 21, 30)
SLOT_27 = ist(2026, 12, 27, 21, 30)
SLOT_JAN3 = ist(2027, 1, 3, 21, 30)


# --------------------------------------------------------------------------- fakes


@dataclass
class FakeTelegram:
    """Fake TelegramClient (tech-design 8.1): records sends; can fail for chosen chats."""

    fail_chats: set[int] = field(default_factory=set)
    sends: list[tuple[int, str]] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        raise AssertionError("B7: the cost line must not fetch updates")

    async def send_message(self, chat_id: int, text: str) -> None:
        if chat_id in self.fail_chats:
            self.failed.append((chat_id, text))
            raise RuntimeError(f"synthetic telegram failure {LEAK_MARKER}")
        self.sends.append((chat_id, text))

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        """M4 (7.3, 11.7): the same message with draft-issue buttons, sent when there are new
        bugs; a failed send in a test is one. It fails and is recorded as `send_message` is."""
        await self.send_message(chat_id, text)

    async def answer_callback(self, callback_id: str) -> None:
        raise AssertionError("B7: the cost line must not answer callbacks")

    def lines(self) -> list[tuple[int, str]]:
        """Each message's cost line. Since M3 (7.3, 11.6) the same message goes on with a blank
        line and the Health section, which `test_m3_daily_checks.py` checks."""
        out = []
        for chat, text in self.sends:
            line, blank, health = text.partition("\n\n")
            assert blank and health.startswith("Health: "), (
                f"B7: the message is the cost line, a blank line and the Health section: {text!r}"
            )
            out.append((chat, line))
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
            raise AssertionError("B7 test: the fake model got an unplanned call")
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
        pytest.fail("B7: the `app` package cannot be found")
    return Path(next(iter(spec.submodule_search_locations)))


@pytest.fixture
def prompt_name() -> Iterator[str]:
    folder = _app_dir() / "prompts"
    made_folder = not folder.exists()
    folder.mkdir(exist_ok=True)
    name = f"zz_b7_acceptance_{uuid.uuid4().hex}"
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
        pytest.fail(f"B7: cannot import {name} ({what}): {exc!r}")


def _parse_ts(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class Env:
    db_path: Path
    prompt: str
    _model: FakeModel | None = None
    _llm: Any = None

    @property
    def cost_line(self) -> ModuleType:
        return _import("app.cost_line", "the weekly cost line, tech-design 7.3")

    @property
    def clock(self) -> ModuleType:
        return _import("app.clock", "the fake clock, F5")

    @property
    def llm_mod(self) -> ModuleType:
        return _import("app.llm", "model calls, F3")

    def users(self, raw: str | None = None) -> Any:
        poller = _import("app.bot.poller", "B1 users")
        return poller.load_users(_users_raw() if raw is None else raw)

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    # --- model spend through F3

    def _llm_obj(self) -> Any:
        if self._llm is None:
            self._model = FakeModel()
            self._llm = self.llm_mod.LLM(self.db_path, self._model)
        return self._llm

    def spend(self, when: datetime, purpose: str, cost_usd: float) -> int:
        """One successful F3 call at `when` costing `cost_usd`; returns its llm_calls id."""
        llm = self._llm_obj()
        assert self._model is not None
        self._model.messages.next.append(_message(round(cost_usd / OUT_PRICE)))
        with self.clock.frozen(when):
            run_id = llm.start_run("test", cap_usd=50.0)
            result = llm.call(
                purpose=purpose,
                run_id=run_id,
                prompt=self.prompt,
                messages=[{"role": "user", "content": "synthetic test message"}],
            )
        return int(result.call_id)

    def failed_call(self, when: datetime, purpose: str) -> None:
        """One F3 call that fails with no usage: charged at its estimate (7.1)."""
        llm = self._llm_obj()
        assert self._model is not None
        self._model.messages.next.append(FakeAPIError(500, "synthetic server error"))
        with self.clock.frozen(when):
            run_id = llm.start_run("test", cap_usd=50.0)
            with pytest.raises(self.llm_mod.LLMError):
                llm.call(
                    purpose=purpose,
                    run_id=run_id,
                    prompt=self.prompt,
                    messages=[{"role": "user", "content": "synthetic test message"}],
                )

    def spend_other(self, when: datetime, cost_usd: float) -> None:
        """An llm_calls row with a purpose in no group, same created_at form as F3's rows.

        F3 refuses unknown purposes, so an `extraction` row is written at `when` and copied
        with `purpose` = capture_step. Both rows stay and both are counted.
        """
        call_id = self.spend(when, "extraction", cost_usd)
        with self.conn() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(llm_calls)") if r[1] != "id"]
            picks = ["?" if c == "purpose" else c for c in cols]
            sql = f"INSERT INTO llm_calls ({', '.join(cols)}) SELECT {', '.join(picks)}"  # noqa: S608
            conn.execute(sql + " FROM llm_calls WHERE id = ?", (OTHER_PURPOSE, call_id))

    # --- reads

    def calls(self) -> list[tuple[str, float, datetime]]:
        with self.conn() as conn:
            rows = conn.execute("SELECT purpose, cost_usd, created_at FROM llm_calls").fetchall()
        return [(str(p), float(c or 0.0), _parse_ts(at)) for p, c, at in rows]

    def cost_runs(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            conn.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM runs WHERE kind = 'cost_weekly' ORDER BY id")
            ]

    def push_events(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute("SELECT * FROM events WHERE type = 'bot_push'")]
        for row in rows:
            payload = row.get("payload")
            row["payload"] = json.loads(payload) if isinstance(payload, str) else (payload or {})
        return rows

    def all_events_text(self) -> str:
        with self.conn() as conn:
            rows = conn.execute("SELECT type, payload FROM events").fetchall()
        return json.dumps([list(r) for r in rows])

    # --- the cost line

    def send(self, client: FakeTelegram, when: datetime, users_raw: str | None = None) -> int:
        cost_line = self.cost_line
        users = self.users(users_raw)
        with self.clock.frozen(when):
            sent = asyncio.run(cost_line.send_due(self.db_path, client, users))
        return int(sent)

    def figures(self, slot: datetime) -> Any:
        with self.conn() as conn:
            return self.cost_line.figures(conn, slot)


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
        pytest.fail(f"B7: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    return Env(db_path, prompt_name)


# --------------------------------------------------------------------------- oracle


@dataclass(frozen=True)
class Expected:
    week: float
    by_group: dict[str, float]
    month: float


def _month_start(slot: datetime) -> datetime:
    s = slot.astimezone(IST)
    return datetime(s.year, s.month, 1, tzinfo=IST)


def _group_of(purpose: str) -> str:
    for name, members in GROUP_MEMBERS.items():
        if purpose in members:
            return name
    return "other"


def expected(env: Env, slot: datetime) -> Expected:
    """7.3 computed by the test: week [slot - 7d, slot), month [1st 00:00 IST, slot)."""
    week_from, month_from = slot - timedelta(days=7), _month_start(slot)
    week = 0.0
    month = 0.0
    groups = {name: 0.0 for name in GROUP_NAMES}
    other = 0.0
    for purpose, cost, at in env.calls():
        if week_from <= at < slot:
            week += cost
            if _group_of(purpose) == "other":
                other += cost
            else:
                groups[_group_of(purpose)] += cost
        if month_from <= at < slot:
            month += cost
    if other > 0:
        groups["other"] = other
    return Expected(week, groups, month)


def line_for(e: Expected, cap: float) -> str:
    parts = ", ".join(f"{name} ${e.by_group[name]:.2f}" for name in GROUP_NAMES)
    if "other" in e.by_group:
        parts += f", other ${e.by_group['other']:.2f}"
    return f"Ladle this week: ${e.week:.2f} ({parts}). Month: ${e.month:.2f} of ${cap:g}."


def _cap(env: Env) -> float:
    cap = getattr(env.llm_mod, "MONTH_CAP_USD", None)
    assert cap is not None, "B7: app.llm.MONTH_CAP_USD is missing (tech-design 7.3 Figures)"
    assert float(cap) == 14.0, "B7: the month cap is $14 (prd 9, cost-estimate)"
    return float(cap)


def _week_of_20_dec(env: Env) -> None:
    """Spend around the 20 Dec slot. Hand-worked figures are in MAIN_* below."""
    # Outside the week and the month: 23:59 IST on 30 Nov is still November in IST
    # (18:29 UTC), and a call exactly at the slot is in the next week.
    env.spend(ist(2026, 11, 30, 23, 59), "note_parse", 0.30)
    env.spend(SLOT_20, "bot_intent", 0.70)
    # In the month, not the week: 1 Dec 00:00 IST (still 30 Nov in UTC) and one minute
    # before the week starts.
    env.spend(ist(2026, 12, 1, 0, 0), "normalization", 0.20)
    env.spend(ist(2026, 12, 13, 21, 29), "bot_intent", 0.50)
    # In the week (and the month).
    env.spend(SLOT_13, "week_plan", 0.04)  # exactly slot - 7 days: included
    env.spend(ist(2026, 12, 15, 9, 0), "bot_intent", 0.0123)
    env.spend(ist(2026, 12, 15, 9, 1), "swap_preference", 0.0045)
    env.spend(ist(2026, 12, 15, 18, 0), "note_parse", 0.002)
    env.spend(ist(2026, 12, 16, 20, 0), "daily_check", 0.031)
    env.spend(ist(2026, 12, 16, 10, 0), "extraction", 0.054)
    env.spend(ist(2026, 12, 16, 10, 1), "normalization", 0.006)
    env.failed_call(ist(2026, 12, 17, 9, 0), "bot_intent")  # estimate 0 in + 2,000 out: $0.02
    env.spend_other(ist(2026, 12, 18, 11, 0), 0.10)  # extraction 0.10 + capture_step 0.10
    env.spend(ist(2026, 12, 20, 21, 29, 59), "extraction", 0.01)


# bot_intent max_tokens is 2,000 (tech-design 7.1, his card 12 Dec), so the failed call is $0.02.
# bot 0.0123 + 0.0045 + 0.002 + 0.02; planner 0.04 + 0.031; intake 0.054 + 0.006 + 0.10 + 0.01;
# other 0.10. Month = week + 0.20 (1 Dec) + 0.50 (13 Dec 21:29).
MAIN_BY_GROUP = {"bot": 0.0388, "planner": 0.071, "intake": 0.17, "other": 0.10}
MAIN_WEEK = 0.3798
MAIN_MONTH = 1.0798
MAIN_LINE = (
    "Ladle this week: $0.38 (bot $0.04, planner $0.07, intake $0.17, other $0.10)."
    " Month: $1.08 of $14."
)


def _amounts(line: str) -> list[float]:
    return [float(x) for x in AMOUNT.findall(line)]


# --------------------------------------------------------------------------- the criterion


def test_B7_cost_line_sunday_2130_one_line_to_kirushanth_equals_llm_calls_sums(env: Env) -> None:
    _week_of_20_dec(env)
    cap = _cap(env)
    want = expected(env, SLOT_20)
    # The oracle agrees with the hand-worked figures, so a shared mistake can't pass.
    assert want.week == pytest.approx(MAIN_WEEK, abs=1e-9)
    assert want.month == pytest.approx(MAIN_MONTH, abs=1e-9)
    assert want.by_group == pytest.approx(MAIN_BY_GROUP, abs=1e-9)
    assert line_for(want, cap) == MAIN_LINE

    client = FakeTelegram()
    sent = env.send(client, SLOT_20)

    assert sent == 1, "B7: one line is sent, to Kirushanth only"
    assert client.lines() == [(K_CHAT, MAIN_LINE)], (
        "B7: Sunday 21:30 sends exactly one line, to the admin (K) and nobody else, with the"
        f" week's and month's llm_calls sums; got {client.sends!r}"
    )
    (line,) = [text for _, text in client.lines()]
    assert "\n" not in line, "B7: the cost line is one line"
    week, bot, planner, intake, other, month, cap_shown = _amounts(line)
    assert week == round(want.week, 2)
    assert (bot, planner, intake, other) == tuple(
        round(want.by_group[n], 2) for n in (*GROUP_NAMES, "other")
    )
    assert month == round(want.month, 2)
    assert cap_shown == cap

    f = env.figures(SLOT_20)
    assert f.week_usd == pytest.approx(want.week, abs=1e-9)
    assert f.month_usd == pytest.approx(want.month, abs=1e-9)
    assert dict(f.by_group) == pytest.approx(want.by_group, abs=1e-9)
    assert f.cap_usd == cap
    assert env.cost_line.render(f) == MAIN_LINE

    # Sent once: a second check in the same slot sends nothing and writes nothing new.
    again = FakeTelegram()
    assert env.send(again, ist(2026, 12, 20, 21, 35)) == 0
    assert again.sends == [] and again.failed == []
    assert len(env.cost_runs()) == 1
    assert len([e for e in env.push_events() if e["payload"].get("kind") == "cost_weekly"]) == 1


# --------------------------------------------------------------------------- contract parts


def test_B7_cost_line_slot_is_latest_sunday_2130_ist(env: Env) -> None:
    cl = env.cost_line
    assert cl.SLOT_TIME == time(21, 30)
    cases = {
        SLOT_20: SLOT_20,
        ist(2026, 12, 20, 21, 29): SLOT_13,
        ist(2026, 12, 20, 23, 0): SLOT_20,
        ist(2026, 12, 23, 12, 0): SLOT_20,  # Wednesday
        ist(2026, 12, 26, 23, 59): SLOT_20,  # Saturday
        ist(2026, 12, 27, 21, 30): SLOT_27,
        datetime(2026, 12, 20, 16, 0, tzinfo=UTC): SLOT_20,  # 21:30 IST given in UTC
        datetime(2026, 12, 20, 15, 59, tzinfo=UTC): SLOT_13,
    }
    for now, slot in cases.items():
        got = cl.latest_slot(now)
        assert got == slot, f"B7: latest_slot({now.isoformat()}) should be {slot.isoformat()}"
        assert got.utcoffset() == timedelta(hours=5, minutes=30), "B7: slot returned in IST"
    with pytest.raises(ValueError):
        cl.latest_slot(datetime(2026, 12, 20, 21, 30))


def test_B7_cost_line_due_sunday_window_and_monday_catch_up(env: Env) -> None:
    cl = env.cost_line
    due_at = {
        ist(2026, 12, 20, 21, 30): SLOT_20,
        ist(2026, 12, 20, 21, 45): SLOT_20,
        ist(2026, 12, 20, 21, 59): SLOT_20,
        datetime(2026, 12, 20, 16, 10, tzinfo=UTC): SLOT_20,
        ist(2026, 12, 21, 7, 0): SLOT_20,  # Monday catch-up
        ist(2026, 12, 21, 13, 0): SLOT_20,
        ist(2026, 12, 21, 21, 55): SLOT_20,
    }
    for now, slot in due_at.items():
        assert cl.due(now) == slot, f"B7: due({now.isoformat()}) should give {slot.isoformat()}"
    not_due = [
        ist(2026, 12, 20, 21, 29),
        ist(2026, 12, 20, 22, 5),  # Sunday after the 30 minutes
        ist(2026, 12, 20, 23, 30),  # quiet hours
        ist(2026, 12, 21, 3, 0),
        ist(2026, 12, 21, 6, 59),
        ist(2026, 12, 21, 22, 5),  # Monday after 22:00
        ist(2026, 12, 22, 10, 0),  # Tuesday: skipped, never sent days late
        ist(2026, 12, 26, 12, 0),
        ist(2026, 12, 27, 21, 0),
    ]
    for now in not_due:
        assert cl.due(now) is None, f"B7: due({now.isoformat()}) should be None"


def test_B7_cost_line_groups_in_order(env: Env) -> None:
    groups = env.cost_line.GROUPS
    pairs = list(groups.items()) if hasattr(groups, "items") else [tuple(p) for p in groups]
    assert [name for name, _ in pairs] == list(GROUP_NAMES)
    assert {name: set(members) for name, members in pairs} == GROUP_MEMBERS


def test_B7_cost_line_figures_shape_and_empty_week(env: Env) -> None:
    cl = env.cost_line
    f = env.figures(SLOT_20)
    assert isinstance(f, cl.CostFigures)
    with pytest.raises(AttributeError):  # frozen (dataclasses.FrozenInstanceError or similar)
        f.week_usd = 1.0  # type: ignore[misc]
    assert f.week_usd == 0.0 and f.month_usd == 0.0
    assert dict(f.by_group) == {"bot": 0.0, "planner": 0.0, "intake": 0.0}, (
        "B7: every group is present with 0.0, and `other` only when above 0"
    )
    assert cl.render(f) == (
        "Ladle this week: $0.00 (bot $0.00, planner $0.00, intake $0.00). Month: $0.00 of $14."
    )


def test_B7_cost_line_render_rounds_each_amount_to_cents(env: Env) -> None:
    cl = env.cost_line
    f = cl.CostFigures(
        week_usd=1.2349,
        by_group={"bot": 0.004, "planner": 1.0, "intake": 0.2309, "other": 0.006},
        month_usd=9.876,
        cap_usd=14.0,
    )
    assert cl.render(f) == (
        "Ladle this week: $1.23 (bot $0.00, planner $1.00, intake $0.23, other $0.01)."
        " Month: $9.88 of $14."
    )


def test_B7_cost_line_consecutive_weeks_and_new_month(env: Env) -> None:
    """Each call is in exactly one week; the month is the IST month containing the slot."""
    _week_of_20_dec(env)
    env.spend(ist(2026, 12, 24, 12, 0), "week_plan", 0.05)
    env.spend(ist(2026, 12, 31, 23, 59), "daily_check", 0.03)  # December in IST
    env.spend(ist(2027, 1, 1, 0, 0), "bot_intent", 0.02)  # January in IST, 31 Dec in UTC
    env.spend(ist(2027, 1, 3, 21, 0), "extraction", 0.04)
    cap = _cap(env)

    client = FakeTelegram()
    assert env.send(client, SLOT_20) == 1
    assert env.send(client, SLOT_27) == 1
    assert env.send(client, SLOT_JAN3) == 1
    lines = [text for _, text in client.lines()]
    assert [chat for chat, _ in client.sends] == [K_CHAT] * 3
    assert lines == [line_for(expected(env, s), cap) for s in (SLOT_20, SLOT_27, SLOT_JAN3)]

    weeks = [env.figures(s).week_usd for s in (SLOT_13, SLOT_20, SLOT_27, SLOT_JAN3)]
    total = sum(c for _, c, at in env.calls() if SLOT_13 - timedelta(days=7) <= at < SLOT_JAN3)
    assert sum(weeks) == pytest.approx(total, abs=1e-9), "B7: weeks never overlap or leave a gap"
    # The $0.70 call at the 20 Dec slot is in the 27 Dec week, not the 20 Dec one.
    assert env.figures(SLOT_27).by_group["bot"] == pytest.approx(0.70, abs=1e-9)
    jan = env.figures(SLOT_JAN3)
    assert jan.month_usd == pytest.approx(0.02 + 0.04, abs=1e-9), "B7: January in IST only"
    assert jan.week_usd == pytest.approx(0.03 + 0.02 + 0.04, abs=1e-9)
    assert len(env.cost_runs()) == 3


def test_B7_cost_line_monday_catch_up_says_what_the_slot_said(env: Env) -> None:
    _week_of_20_dec(env)
    env.spend(ist(2026, 12, 21, 7, 30), "bot_intent", 0.40)  # after the slot: not counted
    client = FakeTelegram()
    assert env.send(client, ist(2026, 12, 21, 6, 59)) == 0, "B7: nothing in quiet hours"
    assert client.sends == [] and env.cost_runs() == []
    assert env.send(client, ist(2026, 12, 21, 8, 0)) == 1
    assert client.lines() == [(K_CHAT, MAIN_LINE)], "B7: figures are taken at the slot"
    assert env.send(client, ist(2026, 12, 21, 9, 0)) == 0, "B7: once per slot"
    assert len(client.sends) == 1


def test_B7_cost_line_sent_sunday_is_not_sent_again_monday(env: Env) -> None:
    client = FakeTelegram()
    assert env.send(client, SLOT_20) == 1
    assert env.send(client, ist(2026, 12, 21, 7, 0)) == 0
    assert len(client.sends) == 1 and len(env.cost_runs()) == 1


def test_B7_cost_line_not_due_sends_and_writes_nothing(env: Env) -> None:
    _week_of_20_dec(env)
    client = FakeTelegram()
    for now in (
        ist(2026, 12, 20, 21, 29),
        ist(2026, 12, 20, 22, 10),
        ist(2026, 12, 22, 10, 0),
        ist(2026, 12, 24, 21, 30),
    ):
        assert env.send(client, now) == 0, f"B7: nothing is due at {now.isoformat()}"
    assert client.sends == [] and client.failed == []
    assert env.cost_runs() == [] and env.push_events() == []


def test_B7_cost_line_runs_row_and_bot_push_event(env: Env) -> None:
    client = FakeTelegram()
    now = ist(2026, 12, 20, 21, 40)
    assert env.send(client, now) == 1
    (run,) = env.cost_runs()
    assert run["outcome"] == "sent"
    assert float(run["cap_usd"]) == 0.0 and float(run["spent_usd"]) == 0.0
    assert _parse_ts(run["started_at"]) == now and _parse_ts(run["ended_at"]) == now
    (event,) = env.push_events()
    payload = event["payload"]
    assert payload.get("kind") == "cost_weekly"
    assert payload.get("job_run_id") == run["id"]
    assert payload.get("delivered") is True
    assert payload.get("user_role") == "k"
    assert event.get("device_role") == "system"


def test_B7_cost_line_every_send_failed_writes_nothing_and_retries(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _week_of_20_dec(env)
    caplog.set_level(logging.DEBUG)
    client = FakeTelegram(fail_chats={K_CHAT})
    assert env.send(client, SLOT_20) == 0
    assert client.failed and client.sends == []
    assert env.cost_runs() == [] and env.push_events() == [], (
        "B7: a send that reached nobody writes nothing, so it is tried again"
    )
    for secret in (str(K_CHAT), str(K_USER), "Ladle this week", LEAK_MARKER):
        assert secret not in caplog.text, "B7: errors are logged by type only"

    client.fail_chats.clear()
    assert env.send(client, ist(2026, 12, 20, 21, 35)) == 1, "B7: retried while still due"
    assert client.lines() == [(K_CHAT, MAIN_LINE)]
    assert len(env.cost_runs()) == 1


def test_B7_cost_line_no_admin_sends_and_writes_nothing(env: Env) -> None:
    client = FakeTelegram()
    assert env.send(client, SLOT_20, users_raw=_users_raw(k_admin=False)) == 0
    assert client.sends == [] and client.failed == []
    assert env.cost_runs() == [] and env.push_events() == []


def test_B7_cost_line_each_admin_by_role_one_event_each(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    both_admin = _users_raw(k_admin=True, w_admin=True)
    client = FakeTelegram(fail_chats={W_CHAT})
    assert env.send(client, SLOT_20, users_raw=both_admin) == 1
    assert [chat for chat, _ in client.sends] == [K_CHAT]
    assert [chat for chat, _ in client.failed] == [W_CHAT], "B7: sends go to k, then w"
    (run,) = env.cost_runs()
    events = sorted(env.push_events(), key=lambda e: str(e["payload"].get("user_role")))
    assert [(e["payload"].get("user_role"), e["payload"].get("delivered")) for e in events] == [
        ("k", True),
        ("w", False),
    ]
    assert all(e["payload"].get("job_run_id") == run["id"] for e in events)
    assert all(e["payload"].get("kind") == "cost_weekly" for e in events)
    for secret in (str(W_CHAT), str(W_USER), LEAK_MARKER):
        assert secret not in caplog.text
    text = env.all_events_text()
    for secret in (str(K_CHAT), str(W_CHAT), str(W_USER), "Ladle this week"):
        assert secret not in text, "B7: no chat IDs or line text in events (prd 8.6)"


def test_B7_cost_line_loop_entry_point(env: Env) -> None:
    cl = env.cost_line
    assert cl.CHECK_EVERY_S == 300
    assert inspect.iscoroutinefunction(cl.run_loop)
    assert inspect.iscoroutinefunction(cl.send_due)
