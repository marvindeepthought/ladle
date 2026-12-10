"""The shopping list (S1; prd 5.8; tech-design 4.2).

Read only. The list holds, each item once: tracked items the next 7 days' plan needs that are
not in stock on the meal's date (`plan`), tracked usual-haul items not in stock today
(`usual_haul`), and any item named by an open `item_out` note (`marked_out`). Staples
(`items.always_stocked = 1`) come only through notes. Tracked items go to the veg shop,
staples to quick commerce.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from app import clock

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


def _staples(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT item FROM items WHERE always_stocked = 1")}


def add_cook_days(day: date, n: int) -> date:
    """The `n`th cook day (Monday to Saturday) after `day` (same as P1's rules.add_cook_days)."""
    while n > 0:
        day += timedelta(days=1)
        if day.weekday() != 6:
            n -= 1
    return day


def _use_soon(conn: sqlite3.Connection, today: date) -> dict[str, list[str]]:
    """item -> [effective_from] of each unexpired, uncancelled use_soon note (prd 5.2 rule 7).

    A note with no effective_from has no effect.
    """
    day = today.isoformat()
    notes: dict[str, list[str]] = defaultdict(list)
    for payload, effective, expires in conn.execute(
        "SELECT payload, effective_from, expires_on FROM notes WHERE type = 'use_soon'"
    ):
        if expires is not None and expires[:10] < day:
            continue  # rule 7 ends when the note expires
        data = _payload(payload)
        cancelled = data.get("cancelled_on")
        if effective is None or (isinstance(cancelled, str) and cancelled[:10] <= day):
            continue
        item = data.get("item")
        if isinstance(item, str) and item:
            notes[item].append(effective[:10])
    return notes


def _stock(
    conn: sqlite3.Connection, today: date, staples: set[str]
) -> dict[str, list[tuple[str | None, str | None]]]:
    """item -> [(bought_on, effective expiry)] of every in-stock pantry row.

    The effective expiry is `expires_on`, moved earlier by a use_soon note on a tracked item
    for rows bought on or before the note's effective_from: min(expires_on, 2 cook days after
    effective_from). The same definition as P1 (prd 5.2 rule 7, P1's hard-rules section).
    """
    use_soon = _use_soon(conn, today)
    stock: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
    for item, bought, expires in conn.execute(
        "SELECT item, bought_on, expires_on FROM pantry_items WHERE status = 'in_stock'"
    ):
        if item not in staples:
            for effective in use_soon.get(item, []):
                if bought is not None and bought[:10] <= effective:
                    soon = add_cook_days(date.fromisoformat(effective), 2).isoformat()
                    expires = soon if expires is None else min(expires[:10], soon)
        stock[item].append((bought, expires))
    return stock


def _payload(text: str) -> dict[str, object]:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _in_stock(rows: list[tuple[str | None, str | None]], on: date) -> bool:
    day = on.isoformat()
    return any(expires is None or expires[:10] >= day for _, expires in rows)


def _planned_needs(conn: sqlite3.Connection, today: date) -> dict[str, set[date]]:
    end = today + timedelta(days=WINDOW_DAYS - 1)
    needs: dict[str, set[date]] = defaultdict(set)
    rows = conn.execute(
        "SELECT m.date, d.main_items FROM meals m JOIN dishes d ON d.id = m.dish_id "
        "WHERE m.status != 'skipped' AND m.date >= ? AND m.date <= ?",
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


def _open_out_notes(conn: sqlite3.Connection, today: date) -> dict[str, list[str | None]]:
    """item -> [effective_from] of each open item_out note."""
    day = today.isoformat()
    notes: dict[str, list[str | None]] = defaultdict(list)
    for payload, effective, expires in conn.execute(
        "SELECT payload, effective_from, expires_on FROM notes WHERE type = 'item_out'"
    ):
        if effective is not None and effective[:10] > day:
            continue
        if expires is not None and expires[:10] < day:
            continue
        data = _payload(payload)
        cancelled = data.get("cancelled_on")
        if isinstance(cancelled, str) and cancelled[:10] <= day:
            continue
        item = data.get("item")
        if isinstance(item, str) and item:
            notes[item].append(effective[:10] if effective else None)
    return notes


def _still_out(effectives: list[str | None], rows: list[tuple[str | None, str | None]]) -> bool:
    """A note stays out until an in-stock row was bought on or after its effective_from."""
    for effective in effectives:
        if effective is None:
            return True
        if not any(bought is not None and bought[:10] >= effective for bought, _ in rows):
            return True
    return False


def shopping_list(conn: sqlite3.Connection, today: date | None = None) -> ShoppingList:
    if today is None:
        today = clock.now_ist().date()
    staples = _staples(conn)
    stock = _stock(conn, today, staples)
    haul = {
        item: (float(qty), str(unit))
        for item, qty, unit in conn.execute("SELECT item, qty, unit FROM usual_haul")
    }
    reasons: dict[str, set[str]] = defaultdict(set)

    for item, days in _planned_needs(conn, today).items():
        if item in staples:
            continue
        if any(not _in_stock(stock.get(item, []), d) for d in days):
            reasons[item].add("plan")

    for item in haul:
        if item not in staples and not _in_stock(stock.get(item, []), today):
            reasons[item].add("usual_haul")

    for item, effectives in _open_out_notes(conn, today).items():
        if _still_out(effectives, stock.get(item, [])):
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
