"""skip_meal and unskip_meal through the bot (issue B8; contract in tech-design 8.8).

Two `ProposalSpec`s on B3's framework (8.4), both of kind `meal`. skip_meal marks one slot
skipped ahead of time; the day still counts when the other slot is cooked (prd 5.7, V1's
`v_counted_days` counts a day until both slots are skipped). unskip_meal puts the slot back to
planned and, when its dishes now break a hard rule, replans it through P4's shared replan path
(`planner.failing_slots`, `replan_day`, `store_replan`; tech-design 6.6), code fill only.

Rows whose status is `replaced` (a side a replan dropped, P4) are never touched here. The
household's reason is not stored: `meals` has no column for it and events carry no free text
(prd 8.6).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from app import planner
from app.bot.proposals import Fields, ProposalSpec, long_day
from app.bot.proposals import _event as event

JOB = "unskip_meal"  # plans.job and plan_generated.job for a replan made by an unskip


def _when(f: Fields) -> str:
    return f"{long_day(f['date'])} {f['slot']}"


def _live_rows(conn: sqlite3.Connection, f: Fields) -> list[tuple[int, int, str]]:
    """(position, dish_id, status) of the slot's rows, a replan's dropped sides left out."""
    return [
        (int(pos), int(dish), str(status))
        for pos, dish, status in conn.execute(
            "SELECT position, dish_id, status FROM meals WHERE household_id = 1 AND date = ? "
            "AND slot = ? AND status != 'replaced' ORDER BY position",
            (f["date"].isoformat(), f["slot"]),
        )
    ]


def _day_skipped(conn: sqlite3.Connection, day: date) -> bool:
    row = conn.execute(
        "SELECT skipped_reason FROM days WHERE household_id = 1 AND date = ?", (day.isoformat(),)
    ).fetchone()
    return row is not None and row[0] is not None


def _dish_name(conn: sqlite3.Connection, dish_id: int) -> str:
    row = conn.execute("SELECT name_en FROM dishes WHERE id = ?", (dish_id,)).fetchone()
    return str(row[0]) if row is not None else "another dish"


def _dishes(conn: sqlite3.Connection, dish_ids: tuple[int, ...]) -> str:
    """`Alpha Kootu with Gamma Poriyal`: a slot's dishes, main first."""
    return " with ".join(_dish_name(conn, d) for d in dish_ids)


def _set_status(conn: sqlite3.Connection, f: Fields, status: str, role: str) -> None:
    rows = _live_rows(conn, f)
    previous = rows[0][2] if rows else None
    conn.execute(
        "UPDATE meals SET status = ?, row_version = row_version + 1 "
        "WHERE household_id = 1 AND date = ? AND slot = ? AND status != 'replaced'",
        (status, f["date"].isoformat(), f["slot"]),
    )
    event(
        conn,
        "meal_status_set",
        {
            "date": f["date"].isoformat(),
            "slot": f["slot"],
            "status": status,
            "changed_by": role,
            "previous_status": previous,
            "via": "bot",
        },
        "household",
    )


# ----------------------------------------------------------------------------- skip_meal


def check_skip(conn: sqlite3.Connection, f: Fields) -> str | None:
    if _day_skipped(conn, f["date"]):
        return f"{long_day(f['date'])} is already skipped."
    rows = _live_rows(conn, f)
    if not rows:
        return f"Nothing is planned for {_when(f)}."
    if rows[0][2] == "skipped":
        return f"{_when(f)} is already skipped."
    return None


def render_skip(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    return f"Skip {_when(f)}?", f"Skipped {_when(f)}."


def apply_skip(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    _set_status(conn, f, "skipped", role)


# ----------------------------------------------------------------------------- unskip_meal


@dataclass(frozen=True)
class Replan:
    """What an unskip will do to the slot: `old` and `new` are its dish ids in position order
    (main first); `new` is None when the dishes stay (they still pass every rule, the slot can't
    be replanned, or the replan picked the same dishes) and `unfilled` is true when no dish
    passes every rule, so the old dishes stay."""

    old: tuple[int, ...]
    new: tuple[int, ...] | None
    unfilled: bool
    result: Any = None


def _replan(conn: sqlite3.Connection, f: Fields) -> Replan:
    """Read the replan an unskip would make, in the caller's transaction state. Only called
    after the slot's rows are back to `planned` (P4's `failing_slots` reads only replannable
    slots)."""
    day: date = f["date"]
    slot: str = f["slot"]
    old = tuple(dish for _, dish, _ in _live_rows(conn, f))
    if slot not in planner.failing_slots(conn, day, slots=(slot,)):
        return Replan(old, None, False)
    result = planner.replan_day(conn, day, (slot,))
    new = tuple(
        m.dish_id
        for m in sorted(result.meals, key=lambda m: m.position)
        if (m.date, m.slot) == (day, slot)
    )
    if not new:
        return Replan(old, None, True, result)
    if new == old:  # same dishes: nothing to store, no new plan version
        return Replan(old, None, False)
    return Replan(old, new, False, result)


def preview(conn: sqlite3.Connection, f: Fields) -> Replan:
    """`_replan` as it would run at Confirm, without writing: the status change is made inside a
    savepoint and rolled back. Code fill is deterministic, so render and apply agree."""
    conn.execute("SAVEPOINT b8_preview")
    try:
        conn.execute(
            "UPDATE meals SET status = 'planned' WHERE household_id = 1 AND date = ? "
            "AND slot = ? AND status != 'replaced'",
            (f["date"].isoformat(), f["slot"]),
        )
        return _replan(conn, f)
    finally:
        conn.execute("ROLLBACK TO b8_preview")
        conn.execute("RELEASE b8_preview")


def check_unskip(conn: sqlite3.Connection, f: Fields) -> str | None:
    if _day_skipped(conn, f["date"]):
        return f"{long_day(f['date'])} is skipped. Unskip the day first."
    rows = _live_rows(conn, f)
    if not rows:
        return f"Nothing is planned for {_when(f)}."
    if rows[0][2] != "skipped":
        return f"{_when(f)} isn't skipped."
    return None


def render_unskip(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    when = _when(f)
    if not _live_rows(conn, f):
        return f"Unskip {when}?", f"Unskipped {when}."
    plan = preview(conn, f)
    if plan.new is not None:
        old, new = _dishes(conn, plan.old), _dishes(conn, plan.new)
        return (
            f"Unskip {when}? {old} no longer fits the rules, so it becomes {new}.",
            f"Unskipped {when}: {new} instead of {old}.",
        )
    if plan.unfilled:
        return (
            f"Unskip {when}? No dish passes every rule now, so it keeps its dishes.",
            f"Unskipped {when}. No dish passes every rule, so it kept its dishes.",
        )
    return f"Unskip {when}?", f"Unskipped {when}."


def apply_unskip(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    _set_status(conn, f, "planned", role)
    plan = _replan(conn, f)
    if plan.result is not None:
        planner.store_replan(conn, plan.result, job=JOB)


SPECS: tuple[ProposalSpec, ...] = (
    ProposalSpec("skip_meal", "meal", check_skip, render_skip, apply_skip),
    ProposalSpec("unskip_meal", "meal", check_unskip, render_unskip, apply_unskip),
)
