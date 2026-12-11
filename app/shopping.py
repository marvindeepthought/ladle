"""The shopping list (S1; prd 5.8; tech-design 4.2).

Read only. The list holds, each item once: tracked items the next 7 days' plan needs that are
not in stock on the meal's date (`plan`), tracked usual-haul items not in stock today
(`usual_haul`), and any item named by an open `item_out` note (`marked_out`). Staples
(`items.always_stocked = 1`) come only through notes. Tracked items go to the veg shop,
staples to quick commerce. Stock, staples and notes are read through `app.rules` (P1,
tech-design 6.3), the one definition the planner uses too.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from app import clock, rules

WINDOW_DAYS = 7  # today and the next 6 days
NOTHING = "Nothing to buy"


@dataclass(frozen=True)
class ShoppingEntry:
    item: str
    reasons: tuple[str, ...]
    qty: float | None = None
    unit: str | None = None


@dataclass(frozen=True)
class ShoppingList:
    veg_shop: list[ShoppingEntry] = field(default_factory=list)
    quick_commerce: list[ShoppingEntry] = field(default_factory=list)


def _context(conn: sqlite3.Connection, today: date) -> rules.Context:
    """Pantry, items and notes through P1's rules, with notes judged as of today."""
    # as_of = today; real stock only, never the assumed usual haul (P3, tech-design 6.8)
    return rules.load_context(conn, today, assume_haul=False)


def _planned_needs(conn: sqlite3.Connection, today: date) -> dict[str, set[date]]:
    end = today + timedelta(days=WINDOW_DAYS - 1)
    needs: dict[str, set[date]] = defaultdict(set)
    rows = conn.execute(
        "SELECT m.date, d.main_items FROM meals m JOIN dishes d ON d.id = m.dish_id "
        "WHERE m.status NOT IN ('skipped', 'replaced') AND m.date >= ? AND m.date <= ?",
        (today.isoformat(), end.isoformat()),
    )
    for day, main_items in rows:
        try:
            items = json.loads(main_items)
        except ValueError:
            continue
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str) and item:
                needs[item].add(date.fromisoformat(day[:10]))
    return needs


def _out_items(ctx: rules.Context, today: date) -> set[str]:
    """Items named by an `item_out` note that are marked out today (rules.is_marked_out)."""
    named = {item for n in ctx.notes if n.type == "item_out" and (item := n.item()) is not None}
    return {item for item in named if rules.is_marked_out(ctx, item, today)}


def shopping_list(conn: sqlite3.Connection, today: date | None = None) -> ShoppingList:
    if today is None:
        today = clock.now_ist().date()
    ctx = _context(conn, today)
    staples = {name for name in ctx.items if rules.is_staple(ctx, name)}
    haul = {
        item: (float(qty), str(unit))
        for item, qty, unit in conn.execute("SELECT item, qty, unit FROM usual_haul")
    }
    reasons: dict[str, set[str]] = defaultdict(set)

    for item, days in _planned_needs(conn, today).items():
        if item in staples:
            continue
        if any(not rules.has_stock_row(ctx, item, d) for d in days):
            reasons[item].add("plan")

    for item in haul:
        if item not in staples and not rules.has_stock_row(ctx, item, today):
            reasons[item].add("usual_haul")

    for item in _out_items(ctx, today):
        reasons[item].add("marked_out")

    veg: list[ShoppingEntry] = []
    quick: list[ShoppingEntry] = []
    for item in sorted(reasons):
        qty, unit = haul.get(item, (None, None))
        entry = ShoppingEntry(item, tuple(sorted(reasons[item])), qty, unit)
        (quick if item in staples else veg).append(entry)
    return ShoppingList(veg_shop=veg, quick_commerce=quick)


def _qty(qty: float) -> str:
    return str(int(qty)) if float(qty).is_integer() else str(qty)


def _line(entry: ShoppingEntry) -> str:
    text = f"- {entry.item}"
    if entry.qty is not None and entry.unit is not None:
        text += f" {_qty(entry.qty)} {entry.unit}"
    if "marked_out" in entry.reasons:
        text += " (marked out)"
    return text


def shopping_reply(conn: sqlite3.Connection, today: date | None = None) -> str:
    result = shopping_list(conn, today)
    if not result.veg_shop and not result.quick_commerce:
        return NOTHING
    lines = ["Shopping list"]
    for title, entries in (
        ("Veg shop", result.veg_shop),
        ("Quick commerce", result.quick_commerce),
    ):
        if entries:
            lines += ["", title, *(_line(e) for e in entries)]
    return "\n".join(lines)
