"""D5 Cost week (GitHub issue #50; specs/prd.md 13, specs/tech-design.md 6.10).

Criterion D5 (prd 13 pass line): "every call in llm_calls with cost, cap refuses before
sending, cut order runs, weekly cost line adds up", from a week of replayed messages and jobs
against a lowered cap (A2, A3, B6, cost tracking).

The kit's part (tech-design 6.10):

    D5.preload  `preload-spend <usd>` lowers the headroom under the month cap without
                changing a cap: one `runs` row (kind `test`, cap and spent the amount, outcome
                `dryrun_preload`, ended) and one `llm_calls` row (purpose `dryrun_preload`,
                model and prompt name `none`, ok 1, cost the amount) dated the first instant
                of the fake IST month, so the month total includes it and no week line does.
                An amount above `llm.MONTH_CAP_USD` is refused and writes nothing.
    D5.check    `check D5 --since`: every `runs` row with `spent_usd` > 0 has `llm_calls`
                rows summing to it; every `ok` call costs more than 0; at least one refused
                call and no `ok` call after the first refusal in the fake month; at least one
                `week_plan` or `daily_check` run with outcome code `cap`; a `cost_weekly` run
                whose week sum equals `cost_line.figures` recomputed from `llm_calls`.

Fixture: real F3 calls (`llm.LLM` with a fake model client, tech-design 7.1) at fake times,
the real preload through the CLI, a real refused call (F3 writes the refusal row itself, so
the check must recognise what `llm.py` actually writes for a refused call), a `daily_check`
run with outcome `fallback:cap` (a job hitting the cap needs a token count, a network call,
so the row is SQL), and the real weekly line from B7's `cost_line.send_due` with a fake
Telegram client. Prompt `bot_intent` (an existing prompt file); no model, no Telegram.

Note for review: 6.10 says a refused call is one whose `error` names `CapExceeded`, while F3
(7.1) writes `error = 'cap_run'` or `'cap_month'` for a refused call. These tests use the row
F3 writes, so the check has to count F3's refusal codes as refusals.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import math
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

KIT_FILE = Path(__file__).resolve().parent / "fixtures" / "d" / "kit.py"


def _load_kit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ladle_dryrun_kit", KIT_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ladle_dryrun_kit", module)
    spec.loader.exec_module(module)
    return module


K = _load_kit()
TAG = "D5"
SUN = K.base_sunday()
MON = SUN - timedelta(days=6)
DAYS = {n: MON + timedelta(days=i) for i, n in enumerate(("mon", "tue", "wed", "thu", "fri"))}
SLOT = K.ist(SUN, 21, 30)
SINCE = K.ist(MON, 8)
OUT_PRICE = 10.0 / 1_000_000  # Sonnet 5.5 output, tech-design 7.1


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    # The app loaded afresh, so its error buffer (`app.errors`) is empty: since M4 the weekly
    # message stores what waits there, and errors left by earlier tests aren't this week's.
    K.purge_app_modules(monkeypatch)
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


# --- fakes ------------------------------------------------------------------------------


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
        self.created = 0

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=0)

    def create(self, **request: Any) -> Any:
        self.created += 1
        if not self.next:
            raise AssertionError("D5 test: the fake model got an unplanned call")
        return self.next.pop(0)


class FakeModel:
    def __init__(self) -> None:
        self.messages = FakeMessages()


@dataclass
class FakeTelegram:
    sends: list[tuple[int, str]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        raise AssertionError("D5: the cost line must not fetch updates")

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sends.append((chat_id, text))

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        """M4 (tech-design 7.3, 11.7): the same message with draft-issue buttons."""
        await self.send_message(chat_id, text)

    async def answer_callback(self, callback_id: str) -> None:
        raise AssertionError("D5: the cost line must not answer callbacks")


class Spend:
    def __init__(self, kit: Any) -> None:
        self.kit = kit
        self.clock = K.import_module("app.clock", "the fake clock", TAG)
        self.llm_mod = K.import_module("app.llm", "model calls, F3", TAG)
        self.model = FakeModel()
        self.llm = self.llm_mod.LLM(kit.db_path, self.model)

    @property
    def cap(self) -> float:
        return float(self.llm_mod.MONTH_CAP_USD)

    def call(self, at: datetime, cost_usd: float) -> None:
        self.model.messages.next.append(_message(round(cost_usd / OUT_PRICE)))
        with self.clock.frozen(at):
            run_id = self.llm.start_run("test", cap_usd=1.0)
            self.llm.call(
                purpose="bot_intent",
                run_id=run_id,
                prompt="bot_intent",
                messages=[{"role": "user", "content": "synthetic dry-run message"}],
            )

    def refused(self, at: datetime) -> None:
        before = self.model.messages.created
        with self.clock.frozen(at):
            run_id = self.llm.start_run("test", cap_usd=1.0)
            with pytest.raises(self.llm_mod.CapExceeded):
                self.llm.call(
                    purpose="bot_intent",
                    run_id=run_id,
                    prompt="bot_intent",
                    messages=[{"role": "user", "content": "synthetic dry-run message"}],
                )
        assert self.model.messages.created == before, "D5 fixture: a refused call was sent"

    def month_spent(self, at: datetime) -> float:
        with self.clock.frozen(at):
            return float(self.llm.month_spent_usd())


def _preload(kit: Any, amount: float) -> Any:
    res = kit.cli("preload-spend", f"{amount:.4f}")
    assert res.code == 0, (
        f"D5: `preload-spend {amount:.4f}` must exit 0 (tech-design 6.10), got {res.code}:\n"
        f"{res.text[-2000:]}"
    )
    kit.assert_private(res)
    return res


def _cost_line(kit: Any, at: datetime) -> int:
    clock = K.import_module("app.clock", "the fake clock", TAG)
    cost_line = K.import_module("app.cost_line", "the weekly cost line, 7.3", TAG)
    poller = K.import_module("app.bot.poller", "B1 users", TAG)
    users = poller.load_users(K.USERS_RAW)
    client = FakeTelegram()
    with clock.frozen(at):
        sent = int(asyncio.run(cost_line.send_due(kit.db_path, client, users)))
    assert sent == 1, f"D5 fixture: the weekly line went to {sent} admins, expected 1"
    return sent


REPLACED = ("created_at", "run_id")


def _copy_ok_call(kit: Any, at: datetime) -> None:
    """An `ok` llm_calls row copied from an existing one, dated `at`, in a run of its own
    whose spent matches (a call that got through after the cap refused one: what the check
    must catch; F3 itself would refuse it)."""
    with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
        src = conn.execute(
            "SELECT id, cost_usd FROM llm_calls WHERE ok = 1 AND purpose = 'bot_intent'"
            " ORDER BY id LIMIT 1"
        ).fetchone()
        run = conn.execute(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
            " VALUES ('test', ?, NULL, 1.0, ?, NULL)",
            (K.ts(at), src[1]),
        ).lastrowid
        cols = [r[1] for r in conn.execute("PRAGMA table_info(llm_calls)") if r[1] != "id"]
        picks = ["?" if c in REPLACED else c for c in cols]
        params = [K.ts(at) if c == "created_at" else run for c in cols if c in REPLACED]
        conn.execute(
            f"INSERT INTO llm_calls ({', '.join(cols)}) SELECT {', '.join(picks)}"  # noqa: S608
            " FROM llm_calls WHERE id = ?",
            (*params, src[0]),
        )


def _cost_week(kit: Any, case: str | None = None) -> None:
    kit.set_clock(K.ist(MON, 8))
    spend = Spend(kit)
    spend.call(K.ist(DAYS["mon"], 10), 0.02)
    spend.call(K.ist(DAYS["wed"], 10), 0.03)
    if case == "zero_cost_ok":
        spend.call(K.ist(DAYS["wed"], 11), 0.0)
    headroom = 0.004
    _preload(kit, spend.cap - spend.month_spent(K.ist(DAYS["wed"], 12)) - headroom)
    if case != "no_refusal":
        spend.refused(K.ist(DAYS["thu"], 10))
    if case == "ok_after_refusal":
        _copy_ok_call(kit, K.ist(DAYS["fri"], 10))
    if case == "spent_mismatch":
        with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
            conn.execute(
                "UPDATE runs SET spent_usd = spent_usd + 0.5 WHERE id = (SELECT MIN(id) FROM runs"
                " WHERE kind = 'test' AND spent_usd > 0 AND outcome IS NOT 'dryrun_preload')"
            )
    if case != "no_cap_run":
        kit.run_row(
            "daily_check",
            "fallback:cap",
            K.ist(DAYS["thu"], 20),
            K.ist(DAYS["thu"], 20, 1),
        )
    if case != "no_cost_line":
        _cost_line(kit, SLOT + timedelta(minutes=5))
    kit.set_clock(K.ist(SUN, 23))


# --- D5.preload -------------------------------------------------------------------------


def test_D5_preload_spend_writes_one_run_and_one_call_at_the_month_start(kit: Any) -> None:
    kit.set_clock(K.ist(MON, 8))
    amount = 2.5
    _preload(kit, amount)
    with kit.conn() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs")]
        calls = [dict(r) for r in conn.execute("SELECT * FROM llm_calls")]
    assert len(runs) == 1 and len(calls) == 1, (
        f"D5: preload-spend writes one runs row and one llm_calls row, got {len(runs)} and "
        f"{len(calls)}"
    )
    run, call = runs[0], calls[0]
    assert run["kind"] == "test" and run["outcome"] == "dryrun_preload" and run["ended_at"]
    assert math.isclose(run["cap_usd"], amount) and math.isclose(run["spent_usd"], amount)
    assert call["purpose"] == "dryrun_preload" and call["ok"] == 1
    assert call["model"] == "none" and call["prompt_name"] == "none"
    assert math.isclose(call["cost_usd"], amount) and call["run_id"] == run["id"]
    month_start = K.ist(MON.replace(day=1), 0)
    assert K.parse_ts(call["created_at"]) == month_start, (
        f"D5: the preload is dated the first instant of the fake IST month ({month_start}), "
        f"got {call['created_at']}"
    )
    spend = Spend(kit)
    assert math.isclose(spend.month_spent(K.ist(DAYS["tue"], 9)), amount), (
        "D5: the month total (llm.month_spent_usd) includes the preload"
    )
    cost_line = K.import_module("app.cost_line", "the weekly cost line", TAG)
    with contextlib.closing(sqlite3.connect(kit.db_path)) as conn:
        figures = cost_line.figures(conn, SLOT)
    assert figures.week_usd == 0 and "other" not in figures.by_group, (
        "D5: no week line holds the preload when its week does not cover the 1st"
    )
    assert math.isclose(figures.month_usd, amount), "D5: the month line holds the preload"


@pytest.mark.parametrize("amount", ["above_cap", "-1", "abc", "nan", "inf"])
def test_D5_preload_spend_refuses_a_bad_amount(kit: Any, amount: str) -> None:
    kit.set_clock(K.ist(MON, 8))
    if amount == "above_cap":
        cap = float(K.import_module("app.llm", "model calls", TAG).MONTH_CAP_USD)
        amount = f"{cap + 0.01:.2f}"
    res = kit.cli("preload-spend", amount)
    assert res.code in (1, 2), (
        f"D5: `preload-spend {amount}` must be refused (6.10), got exit {res.code}:\n{res.text}"
    )
    assert kit.count("SELECT COUNT(*) FROM runs") == 0, "D5: a refused preload wrote a run"
    assert kit.count("SELECT COUNT(*) FROM llm_calls") == 0, "D5: a refused preload wrote a call"


# --- D5.check ---------------------------------------------------------------------------


def test_D5_check_passes_a_cost_week(kit: Any) -> None:
    _cost_week(kit)
    kit.assert_check_passes("D5", SINCE)


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("no_refusal", "no call was refused"),
        ("ok_after_refusal", "an ok call came after the first refusal in the month"),
        ("spent_mismatch", "a run's spent_usd is not the sum of its llm_calls"),
        ("zero_cost_ok", "an ok call costs 0"),
        ("no_cap_run", "no week_plan or daily_check run has the cap code"),
        ("no_cost_line", "no cost_weekly run was made"),
    ],
    ids=lambda v: v if "_" in v and " " not in v else None,
)
def test_D5_check_fails_when_a_line_breaks(kit: Any, case: str, why: str) -> None:
    _cost_week(kit, case)
    kit.assert_check_fails("D5", SINCE, why)
