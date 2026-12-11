"""Swap a meal: options, the rule check and the write (issue B5; contract in tech-design 8.6).

The rule side of the bot's swap_meal action. Pure functions over `rules.Context` and the plan
(`slot_options`, `named_option`, `refusal_text`) plus thin readers (`load_slot`) and the
`swap_meal` `ProposalSpec` (`SPEC`). Every check is `rules.check` / `rules.candidates` /
`rules.score`, never a copy of a rule. No Telegram and no model here (`app.bot.swap` has those).

A swap passes when it adds no hard-rule violation to the stored plan (rule 4 left out: P4's
daily check replans another unlocked slot for a perishable a hand swap drops). The confirmed
swap rewrites the slot through `planner.write_slot` in a new plan version, locks it (prd 2,
"locked meal") and writes `meal_swapped` with `via` `bot`.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from app import __version__, clock, events, planner, rules
from app.bot.proposals import ProposalSpec, long_day
from app.rules import Context, Meal, Violation

OPTION_LIMIT = 3  # prd 5.7: up to 3 dishes offered
POOL_LIMIT = 15  # [guess] candidates the preference call sees
PLAN_STATUSES = ("planned", "changed")  # in the plan; skipped and replaced are not
SWAP_JOB = "swap"

Fields = Mapping[str, Any]


class SwapRefused(ValueError):
    """A swap that can't be proposed; `text` is the code-written reply."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(code)
        self.code = code
        self.text = text


@dataclass(frozen=True)
class Option:
    main: int
    side: int | None
    score: float


@dataclass(frozen=True)
class Slot:
    """A slot judged on `today`: the context, the plan from `today` and the slot's rows."""

    ctx: Context
    plan: tuple[Meal, ...]
    day: date
    slot: str

    @property
    def current(self) -> tuple[Meal, ...]:
        return tuple(m for m in self.plan if (m.date, m.slot) == (self.day, self.slot))

    @property
    def others(self) -> tuple[Meal, ...]:
        return tuple(m for m in self.plan if (m.date, m.slot) != (self.day, self.slot))

    def at(self, position: int) -> int | None:
        return next((m.dish_id for m in self.current if m.position == position), None)


# ----------------------------------------------------------------------------- reading


def load_plan(conn: sqlite3.Connection, today: date, household_id: int = 1) -> tuple[Meal, ...]:
    """Every meals row dated `today` or later that is in the plan (8.6)."""
    return tuple(
        Meal(date.fromisoformat(d), s, int(p), int(dish), bool(locked))
        for d, s, p, dish, locked, status in conn.execute(
            "SELECT date, slot, position, dish_id, locked, status FROM meals"
            " WHERE household_id = ? AND date >= ? ORDER BY date, slot, position",
            (household_id, today.isoformat()),
        )
        if status in PLAN_STATUSES
    )


def slot_refusal(conn: sqlite3.Connection, day: date, slot: str) -> SwapRefused | None:
    """The refusals checked before anything else (8.6), in order."""
    row = conn.execute(
        "SELECT skipped_reason FROM days WHERE household_id = 1 AND date = ?", (day.isoformat(),)
    ).fetchone()
    if row is not None and row[0] is not None:
        return SwapRefused("day_skipped", f"{long_day(day)} is skipped.")
    statuses = [
        r[0]
        for r in conn.execute(
            "SELECT status FROM meals WHERE household_id = 1 AND date = ? AND slot = ?",
            (day.isoformat(), slot),
        )
    ]
    if any(s in PLAN_STATUSES for s in statuses):
        return None
    if statuses:
        return SwapRefused("slot_skipped", f"{long_day(day)} {slot} is skipped.")
    return SwapRefused("not_planned", f"Nothing is planned for {long_day(day)} {slot}.")


def load_slot(conn: sqlite3.Connection, day: date, slot: str, today: date) -> Slot:
    """The slot judged on `today`; raises `SwapRefused` for the 8.6 refusals."""
    refusal = slot_refusal(conn, day, slot)
    if refusal is not None:
        raise refusal
    return Slot(rules.load_context(conn, today), load_plan(conn, today), day, slot)


# ----------------------------------------------------------------------------- the rules


def _key(v: Violation) -> tuple[Any, ...]:
    return (v.rule, v.code, v.date, v.slot, v.position, v.dish_id, v.item)


def new_violations(s: Slot, composition: Sequence[Meal]) -> list[Violation]:
    """Violations `composition` adds to the plan in place of the slot's current rows (rule 4
    left out), lowest rule first, then `rules.check`'s order."""
    before = {_key(v) for v in rules.check([*s.others, *s.current], s.ctx) if v.rule != 4}
    after = rules.check([*s.others, *composition], s.ctx)
    added = [v for v in after if v.rule != 4 and _key(v) not in before]
    return sorted(added, key=lambda v: v.rule)  # stable: keeps check's order within a rule


def _meals(s: Slot, main: int, side: int | None) -> list[Meal]:
    out = [Meal(s.day, s.slot, 0, main)]
    if side is not None:
        out.append(Meal(s.day, s.slot, 1, side))
    return out


def side_for(s: Slot, main: int) -> int | None:
    """Rule 8, as P2's code fill: a main with `needs_side` keeps the current side when it is of
    that kind and still a candidate, else the top-scoring side of the kind; others get none."""
    kind = s.ctx.dishes[main].needs_side
    if kind is None:
        return None
    main_meal = Meal(s.day, s.slot, 0, main)
    sides = [
        d
        for d in rules.candidates(s.ctx, s.day, s.slot, [*s.others, main_meal], side=True)
        if s.ctx.dishes[d].side_kind == kind
    ]
    current = s.at(1)
    if current is not None and current in sides:
        return current
    if not sides:
        return None
    return max(sides, key=lambda d: (rules.score(s.ctx, d, s.day, list(s.others)), -d))


def _score(s: Slot, main: int) -> float:
    return planner.score_value(rules.score(s.ctx, main, s.day, list(s.others)))


def slot_options(
    s: Slot, *, exclude: Sequence[int] = (), limit: int = OPTION_LIMIT
) -> list[Option]:
    """Mains that pass for the slot, with their side, best score first, ties to the lower id."""
    skip = {s.at(0), *exclude}
    out: list[Option] = []
    for main in rules.candidates(s.ctx, s.day, s.slot, list(s.others)):
        if main in skip:
            continue
        side = side_for(s, main)
        if new_violations(s, _meals(s, main, side)):
            continue
        out.append(Option(main, side, _score(s, main)))
    out.sort(key=lambda o: (-o.score, o.main))
    return out[:limit]


def _name(ctx: Context, dish_id: int | None) -> str:
    dish = ctx.dishes.get(dish_id) if dish_id is not None else None
    return dish.name_en if dish is not None else "That dish"


def refusal_text(s: Slot, v: Violation) -> str:
    """The sentence naming the rule a violation breaks (8.6); catalog names only."""
    dish = _name(s.ctx, v.dish_id)
    if v.rule == 1:
        return f"{dish} isn't in the catalog."
    if v.rule == 2:
        return f"No {v.item} in stock on {long_day(v.date or s.day)}."
    if v.rule == 3:
        found = s.ctx.dishes.get(v.dish_id) if v.dish_id is not None else None
        gap = found.gap if found is not None else rules.DEFAULT_GAP
        return f"{dish} was planned too recently (it needs {gap} cook days between)."
    if v.rule == 5:
        return f"{dish} isn't a {v.slot or s.slot} dish."
    if v.rule == 6:
        return f"A note says no {v.item}." if v.item else f"A note says no {dish}."
    if v.rule == 8:
        found = s.ctx.dishes.get(v.dish_id) if v.dish_id is not None else None
        kind = found.needs_side if found is not None and found.needs_side else "side"
        return f"{dish} needs a {kind} side and none fits that day."
    return f"{dish} breaks a rule for that meal."


def named_option(s: Slot, dish_id: int) -> Option:
    """The composition for a named dish, or `SwapRefused` (`same_dish`, `side_kind`, `rules`)."""
    dish = s.ctx.dishes[dish_id]
    where = f"{long_day(s.day)} {s.slot}"
    main = s.at(0)
    if dish.side:
        if dish_id == s.at(1):
            raise SwapRefused("same_dish", f"{dish.name_en} is already planned for {where}.")
        main_dish = s.ctx.dishes.get(main) if main is not None else None
        if main is None or main_dish is None or main_dish.needs_side != dish.side_kind:
            raise SwapRefused("side_kind", f"{dish.name_en} doesn't go with {_name(s.ctx, main)}.")
        option = Option(main, dish_id, _score(s, main))
    else:
        if dish_id == main:
            raise SwapRefused("same_dish", f"{dish.name_en} is already planned for {where}.")
        option = Option(dish_id, side_for(s, dish_id), _score(s, dish_id))
    broken = new_violations(s, _meals(s, option.main, option.side))
    if broken:
        raise SwapRefused("rules", refusal_text(s, broken[0]))
    return option


# ----------------------------------------------------------------------------- the proposal


def fields_for(s: Slot, option: Option, offered_rank: int | None) -> dict[str, Any]:
    """The stored proposal fields (8.6 The proposal)."""
    return {
        "date": s.day,
        "slot": s.slot,
        "main": option.main,
        "side": option.side,
        "from_main": s.at(0),
        "from_side": s.at(1),
        "offered_rank": offered_rank,
    }


def _today() -> date:
    return clock.now_ist().date()


def _check(conn: sqlite3.Connection, f: Fields, today: date | None = None) -> str | None:
    try:
        s = load_slot(conn, f["date"], f["slot"], today or _today())
    except SwapRefused as refused:
        return refused.text
    broken = new_violations(s, _meals(s, int(f["main"]), f.get("side")))
    return refusal_text(s, broken[0]) if broken else None


def _labels(conn: sqlite3.Connection, ids: Sequence[int | None]) -> str:
    out = []
    for dish_id in ids:
        if dish_id is None:
            continue
        row = conn.execute(
            "SELECT name_en, name_ta FROM dishes WHERE id = ?", (dish_id,)
        ).fetchone()
        if row is not None:
            out.append(f"{row[0]} ({row[1]})" if row[1] else str(row[0]))
    return ", ".join(out)


def _render(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    where = f"{long_day(f['date'])} {f['slot']}"
    old = _labels(conn, [f.get("from_main"), f.get("from_side")])
    new = _labels(conn, [f.get("main"), f.get("side")])
    return f"Swap {where}: {old} → {new}?", f"Swapped {where} to {new}."


def _apply(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    day, slot = f["date"], f["slot"]
    main, side = int(f["main"]), f.get("side")
    version = planner.new_plan_version(conn, job=SWAP_JOB)
    meals = [Meal(day, slot, 0, main)]
    if side is not None:
        meals.append(Meal(day, slot, 1, int(side)))
    planner.write_slot(conn, day, slot, meals, plan_version=version, locked=True)
    side_only = main == f.get("from_main")
    from_dish = f.get("from_side") if side_only else f.get("from_main")
    to_dish = side if side_only else main
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": "meal_swapped",
            "device_role": "household",
            "app_version": __version__,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": {
                "date": day.isoformat(),
                "slot": slot,
                "from_dish": int(from_dish) if from_dish is not None else int(main),
                "to_dish": int(to_dish) if to_dish is not None else int(main),
                "offered_rank": f.get("offered_rank"),
                "via": "bot",
            },
        },
    )


SPEC = ProposalSpec(
    "swap_meal", "meal", _check, _render, _apply, recheck=lambda conn, f: _check(conn, f)
)

__all__ = [
    "OPTION_LIMIT",
    "POOL_LIMIT",
    "SPEC",
    "Option",
    "Slot",
    "SwapRefused",
    "fields_for",
    "load_plan",
    "load_slot",
    "named_option",
    "new_violations",
    "refusal_text",
    "side_for",
    "slot_options",
    "slot_refusal",
]
