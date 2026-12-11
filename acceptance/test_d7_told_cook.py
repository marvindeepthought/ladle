"""D7 Told-the-cook (GitHub issue #52; specs/prd.md 13 and 12 W7, specs/tech-design.md 6.10).

Criterion D7 (prd 13 pass line): "first answer saved, other copy updated, change kept,
unanswered day counted as not followed", on a fake clock: the 8 PM question to both, one
answers, the other changes it the next day.

Seeing the other phone's copy edited is the runbook's (`specs/dry-runs.md`). The kit's part
is `check D7 --since` (tech-design 6.10), for a cook date since --since:

    - a `told_cook_question` run, and one delivered `bot_push` of kind `told_cook_question`
      per user with `told_cook: true`;
    - a `told_cook_answered` with `via` `button` and no `previous_answer`;
    - a later `told_cook_answered` for the same date with `via` `typed` and
      `previous_answer` set, matching `days.told_cook`;
    - an asked date with no answer counted as not followed in `v_followed_share_weekly`.

Fixture, written as B6 writes it (tech-design 8.7): the question's `runs` row (kind
`told_cook_question`, outcome `sent`) and one `bot_push` per recipient; the button answer and
the typed change as `days.told_cook` plus `told_cook_answered` events. Two users, both
`told_cook: true` (BOT_USERS passed to the CLI). The fake Monday is asked and answered "yes"
by button, then changed to "no" by a typed answer on Tuesday; the fake Tuesday is asked and
never answered.
"""

from __future__ import annotations

import contextlib
import importlib.util
import sqlite3
import sys
from collections.abc import Iterator
from datetime import date, datetime, timedelta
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
TAG = "D7"
SUN = K.base_sunday()
MON = SUN - timedelta(days=6)
TUE = MON + timedelta(days=1)
SINCE = K.ist(MON, 19)


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


def _ask(kit: Any, day: date, roles: tuple[str, ...] = ("k", "w")) -> None:
    at = K.ist(day, 20, 0, 30)
    run_id = kit.run_row("told_cook_question", "sent", at, at)
    for role in roles:
        kit.push("told_cook_question", at, role, run_id=run_id)


def _answer(kit: Any, day: date, answer: str, previous: str | None, via: str, at: datetime) -> None:
    with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO days (date, told_cook) VALUES (?, ?)"
            " ON CONFLICT DO UPDATE SET told_cook = excluded.told_cook",
            (day.isoformat(), answer),
        )
    kit.record(
        "told_cook_answered",
        {"date": day.isoformat(), "answer": answer, "previous_answer": previous, "via": via},
        at,
    )


def _evening(kit: Any, case: str | None = None) -> None:
    _ask(kit, MON, ("k",) if case == "one_question" else ("k", "w"))
    if case == "typed_first":
        _answer(kit, MON, "yes", None, "typed", K.ist(MON, 20, 5))
    else:
        _answer(kit, MON, "yes", None, "button", K.ist(MON, 20, 5))
    if case != "no_change":
        _answer(kit, MON, "no", "yes", "typed", K.ist(TUE, 9, 30))
    if case == "days_stale":
        with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
            conn.execute("UPDATE days SET told_cook = 'yes' WHERE date = ?", (MON.isoformat(),))
    if case != "no_unanswered":
        _ask(kit, TUE)


def _followed(kit: Any) -> list[dict[str, Any]]:
    with kit.conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM v_followed_share_weekly")]


def test_D7_check_passes_an_evening_and_a_change(kit: Any) -> None:
    _evening(kit)
    # The fixture reads as V1 reads it: Monday followed (latest answer "no"), Tuesday not.
    week = [r for r in _followed(kit) if r["week_start"] == MON.isoformat()]
    assert week and week[0]["counted_days"] == 2 and week[0]["followed_days"] == 1, (
        f"D7 fixture: v_followed_share_weekly reads {week}"
    )
    kit.set_clock(K.ist(TUE, 22, 30))
    kit.assert_check_passes("D7", SINCE)


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("one_question", "the question reached only one of the two told_cook users"),
        ("typed_first", "the first answer was not a button answer"),
        ("no_change", "the answer was never changed by a typed answer"),
        ("days_stale", "days.told_cook does not match the latest answer"),
        ("no_unanswered", "no asked date was left unanswered"),
    ],
    ids=lambda v: v if "_" in v and " " not in v else None,
)
def test_D7_check_fails_when_a_line_breaks(kit: Any, case: str, why: str) -> None:
    _evening(kit, case)
    kit.set_clock(K.ist(TUE, 22, 30))
    kit.assert_check_fails("D7", SINCE, why)


def test_D7_check_reads_only_since(kit: Any) -> None:
    _evening(kit)
    kit.set_clock(K.ist(TUE, 22, 30))
    kit.assert_check_fails("D7", K.ist(TUE, 19), "Monday's question and answers are before it")
