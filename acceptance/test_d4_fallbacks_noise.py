"""D4 Fallbacks and noise (GitHub issue #49; specs/prd.md 13, specs/tech-design.md 6.10).

Criterion D4 (prd 13 pass line): "one 2-line message per run to both, no repeats, quiet hours
respected", with each fallback forced (no bill, model failure, relaxed rule, cap hit) across
a replayed week (W12, W13, W15, prd 5.1 step 7).

Reading the two lines on both phones is the runbook's (`specs/dry-runs.md`). The kit's part
(tech-design 6.10):

    D4.force  `job <name> --force model_error` points the job's model client at a closed
              local port, so every model call fails with a connection error, the job takes
              its `model_error` path, and no request leaves the machine.
    D4.check  `check D4 --since`: at least one run each with `no_bill`, `model_error`, `cap`
              and `relaxation` or `filled_by_code`; every such run has exactly one
              `fallback_notices` row; each sent notice has one delivered `bot_push` kind
              `fallback` per user; none sent between 22:00 and 07:00 IST except for
              `week_plan`; a run whose causes repeat the previous run's was decided quiet.

Fixture for the check: `runs` rows (F3's columns, F3's time form), `fallback_notices` rows
(F4) and `bot_push` events as P5 writes them (tech-design 6.9), for two users (BOT_USERS
passed to the CLI). `sent_at` is written as an ISO UTC time; 6.9 leaves its form open, and
the push events carry the same time as `server_ts`.

The forced model error uses a synthetic key built at runtime (never a real one); the CLI runs
with H7's no-network rule installed in the subprocess and every proxy at a local counter, and
the test fails if anything tried to leave the machine.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sqlite3
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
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
TAG = "D4"
SUN = K.base_sunday()
PREV_SUN = SUN - timedelta(days=7)
MON = PREV_SUN + timedelta(days=1)
DAY = {name: MON + timedelta(days=i) for i, name in enumerate(("mon", "tue", "wed", "thu"))}
SINCE = K.ist(PREV_SUN, 20)


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


# --- D4.force ---------------------------------------------------------------------------


def test_D4_force_model_error_takes_the_model_error_path_offline(kit: Any) -> None:
    kit.seed_catalog()
    kit.set_clock(K.ist(SUN, 21))
    res = kit.cli(
        "job", "week_plan", "--force", "model_error", extra={"ANTHROPIC_API_KEY": K.FAKE_KEY}
    )
    assert res.code == 0, (
        f"D4: `job week_plan --force model_error` must run the job to its fallback and exit "
        f"0 (tech-design 6.10), got {res.code}:\n{res.text[-2500:]}"
    )
    kit.assert_private(res)
    with kit.conn() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs WHERE kind = 'week_plan'")]
        calls = [dict(r) for r in conn.execute("SELECT ok, error FROM llm_calls")]
        lunch = conn.execute(
            "SELECT COUNT(*) FROM meals WHERE date = ? AND slot = 'lunch'",
            ((SUN + timedelta(days=1)).isoformat(),),
        ).fetchone()[0]
    assert len(runs) == 1, f"D4: one week_plan run expected, got {len(runs)}"
    outcome = str(runs[0]["outcome"] or "")
    codes = outcome.removeprefix("fallback:").split(",") if outcome.startswith("fallback:") else []
    assert "model_error" in codes, (
        f"D4: a forced model error must put `model_error` in the run's outcome (6.9), got "
        f"{outcome!r}"
    )
    assert calls, "D4: the job tried the model (the key is set), so llm_calls has its attempts"
    assert all(c["ok"] == 0 for c in calls), "D4: no model call can succeed when forced to fail"
    assert lunch >= 1, "D4: with the model failing, code planned the week (Monday lunch)"
    assert not kit.blocked() and kit.recorder.connections == 0, (
        "D4: a forced model error must never send a request off the machine"
    )


def test_D4_force_accepts_only_model_error(kit: Any) -> None:
    kit.seed_catalog()
    kit.set_clock(K.ist(SUN, 21))
    res = kit.cli("job", "week_plan", "--force", "telegram_error")
    assert res.code == 2, f"D4: `--force` takes only model_error: exit 2, got {res.code}"
    assert kit.count("SELECT COUNT(*) FROM runs") == 0, "D4: a usage error ran the job"


# --- D4.check ---------------------------------------------------------------------------


class Week:
    def __init__(self, kit: Any) -> None:
        self.kit = kit

    def run(self, kind: str, codes: str, start: datetime) -> int:
        return int(self.kit.run_row(kind, f"fallback:{codes}", start, start + timedelta(minutes=1)))

    def notice(self, run_id: int, codes: str, sent: datetime | None) -> None:
        with contextlib.closing(sqlite3.connect(self.kit.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO fallback_notices (run_id, reasons, sent_at) VALUES (?, ?, ?)",
                (run_id, json.dumps(codes.split(",")), K.ts(sent) if sent else None),
            )

    def sent(
        self, kind: str, codes: str, start: datetime, sent: datetime, roles: tuple[str, ...]
    ) -> int:
        run_id = self.run(kind, codes, start)
        self.notice(run_id, codes, sent)
        for role in roles:
            self.kit.push("fallback", sent, role, run_id=run_id)
        return run_id


BOTH = ("k", "w")


def _week(kit: Any, case: str | None = None) -> None:
    w = Week(kit)
    # Sunday 21:00 week plan with no bill: sent to both.
    w.sent("week_plan", "no_bill", K.ist(PREV_SUN, 21), K.ist(PREV_SUN, 21, 3), BOTH)
    # Monday's daily check: the model failed.
    roles = ("k",) if case == "one_push" else BOTH
    w.sent("daily_check", "model_error", K.ist(DAY["mon"], 20), K.ist(DAY["mon"], 20, 3), roles)
    # Tuesday: the same cause again, so decided quiet (no message).
    if case == "repeat_sent":
        w.sent("daily_check", "model_error", K.ist(DAY["tue"], 20), K.ist(DAY["tue"], 20, 3), BOTH)
    else:
        rid = w.run("daily_check", "model_error", K.ist(DAY["tue"], 20))
        w.notice(rid, "model_error", None)
    # Wednesday: the cap was hit.
    if case == "quiet_hours":
        w.sent("daily_check", "cap", K.ist(DAY["wed"], 22, 30), K.ist(DAY["wed"], 22, 33), BOTH)
    elif case != "no_cap":
        w.sent("daily_check", "cap", K.ist(DAY["wed"], 20), K.ist(DAY["wed"], 20, 3), BOTH)
    # Thursday: a relaxed rule.
    if case == "no_notice":
        w.run("daily_check", "relaxation", K.ist(DAY["thu"], 20))
    else:
        w.sent("daily_check", "relaxation", K.ist(DAY["thu"], 20), K.ist(DAY["thu"], 20, 3), BOTH)
    # The next Sunday's week plan, code-filled, sent at 22:30: a week_plan may go out in the
    # quiet hours (6.9).
    w.sent(
        "week_plan",
        "filled_by_code,no_bill",
        K.ist(SUN, 22, 25),
        K.ist(SUN, 22, 30),
        BOTH,
    )
    # A clean run of each kind: never messaged, never counted against anything.
    kit.run_row("daily_check", "ok", K.ist(DAY["thu"] + timedelta(days=1), 20),
                K.ist(DAY["thu"] + timedelta(days=1), 20, 1))  # fmt: skip


def test_D4_check_passes_a_week_of_forced_fallbacks(kit: Any) -> None:
    _week(kit)
    kit.set_clock(K.ist(SUN, 23))
    kit.assert_check_passes("D4", SINCE)


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("no_cap", "no run had the cap fallback"),
        ("one_push", "a sent notice reached only one of the two users"),
        ("repeat_sent", "a run repeating the previous run's causes was sent, not quiet"),
        ("quiet_hours", "a daily_check notice was sent at 22:33 IST"),
        ("no_notice", "a fallback run has no fallback_notices row"),
    ],
    ids=lambda v: v if "_" in v and " " not in v else None,
)
def test_D4_check_fails_when_a_line_breaks(kit: Any, case: str, why: str) -> None:
    _week(kit, case)
    kit.set_clock(K.ist(SUN, 23))
    kit.assert_check_fails("D4", SINCE, why)


def test_D4_check_reads_only_runs_since(kit: Any) -> None:
    _week(kit)
    kit.set_clock(K.ist(SUN, 23))
    kit.assert_check_fails(
        "D4", K.ist(DAY["thu"], 21), "the no_bill, model_error and cap runs are before --since"
    )
