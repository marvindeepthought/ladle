"""The hard rules (prd 5.2, rules 1 to 7), as pure functions (P1, tech-design 6.3).

Nothing here reads the clock, calls a model or writes anything. `load_context` and the shop
readers it uses (`shop_bill`, `usual_haul_pantry`, `assumed_haul`, P3) are the only functions
that touch the database, and they only read. The planner (P2) and the daily check
(P4) build candidates and check plans with these functions; the bot re-checks a swap with
`check` before proposing it.

Words shared with S1 (shopping list) and P6 (notes), agreed between the threads 10 Dec:

- a note is *open* on day D when `effective_from` is NULL or <= D, `expires_on` is NULL or
  >= D, and its payload has no `cancelled_on` date <= D;
- payloads: `exclude_item`, `item_out` and `use_soon` carry {"item": ...}; `exclude_dish`
  carries {"dish_id": ...};
- a *staple* is an `items` row with `always_stocked = 1`; every other item (including one not
  in `items`) is *tracked*;
- an item is *marked out* on D while an open `item_out` note names it and no `in_stock`
  pantry row for it was bought on or after the note's `effective_from`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

COOK_WEEKDAYS = frozenset({0, 1, 2, 3, 4, 5})  # Monday to Saturday (date.weekday())
SLOTS = ("lunch", "dinner")
DEFAULT_GAP = 3  # cook days (prd 5.2 rule 3, [guess]); sides never go below it
USE_SOON_COOK_DAYS = 2  # prd 5.2 rule 7 [guess]
IN_STOCK = "in_stock"


# --- cook days ------------------------------------------------------------------------------


def is_cook_day(d: date) -> bool:
    return d.weekday() in COOK_WEEKDAYS


def cook_days_between(a: date, b: date) -> int:
    """Cook days d with a < d <= b (0 when b <= a)."""
    if b <= a:
        return 0
    days = (b - a).days
    weeks, rest = divmod(days, 7)
    count = weeks * len(COOK_WEEKDAYS)
    for i in range(1, rest + 1):
        if is_cook_day(a + timedelta(days=weeks * 7 + i)):
            count += 1
    return count


def add_cook_days(d: date, n: int) -> date:
    """The nth cook day after d (n >= 1); d itself for n == 0."""
    if n < 0:
        raise ValueError("n must be 0 or more")
    out = d
    while n:
        out += timedelta(days=1)
        if is_cook_day(out):
            n -= 1
    return out


def week_slots(monday: date) -> list[tuple[date, str]]:
    """The 12 (date, slot) pairs Monday to Saturday, lunch before dinner."""
    if monday.weekday() != 0:
        raise ValueError("week_slots needs a Monday")
    return [(monday + timedelta(days=i), slot) for i in range(6) for slot in SLOTS]


def next_sunday_after(d: date) -> date:
    return d + timedelta(days=(6 - d.weekday()) or 7)


# --- types ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Dish:
    id: int
    name_en: str
    slots: frozenset[str]
    main_items: tuple[str, ...]
    side: bool
    repeat_gap_days: int
    active: bool
    name_ta: str = ""  # P2: reasons may not name another dish in either language (G9)
    needs_side: str | None = None  # P2, rule 8: the side kind a main needs (veg, curry, chutney)
    side_kind: str | None = None  # P2, rule 8: a side's kind

    @property
    def gap(self) -> int:
        """The repeat gap in cook days; sides always keep at least the default (rule 3)."""
        return max(self.repeat_gap_days, DEFAULT_GAP) if self.side else self.repeat_gap_days


@dataclass(frozen=True)
class Item:
    item: str
    perishable: bool
    always_stocked: bool


@dataclass(frozen=True)
class PantryItem:
    item: str
    status: str
    bought_on: date | None
    expires_on: date | None


@dataclass(frozen=True)
class Note:
    id: int
    type: str
    payload: dict[str, Any]
    effective_from: date | None
    expires_on: date | None

    def cancelled_on(self) -> date | None:
        raw = self.payload.get("cancelled_on")
        return _parse_date(raw) if isinstance(raw, str) else None

    def is_open(self, d: date) -> bool:
        if self.effective_from is not None and self.effective_from > d:
            return False
        if self.expires_on is not None and self.expires_on < d:
            return False
        cancelled = self.cancelled_on()
        return cancelled is None or cancelled > d

    def item(self) -> str | None:
        raw = self.payload.get("item")
        return raw if isinstance(raw, str) and raw else None

    def dish_id(self) -> int | None:
        raw = self.payload.get("dish_id")
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


@dataclass(frozen=True)
class Meal:
    date: date
    slot: str
    position: int
    dish_id: int
    locked: bool = False


@dataclass(frozen=True)
class Context:
    dishes: dict[int, Dish]
    items: dict[str, Item]
    pantry: tuple[PantryItem, ...]
    notes: tuple[Note, ...]
    history: tuple[Meal, ...]
    next_shop: date
    # The day notes are judged on for rule 7 (use_soon): load_context sets the plan's first
    # day, the shopping list sets today. None judges each note on the day being checked.
    as_of: date | None = None


@dataclass(frozen=True)
class Violation:
    rule: int
    code: str
    date: date | None = None
    slot: str | None = None
    position: int | None = None
    dish_id: int | None = None
    item: str | None = None


# --- loading --------------------------------------------------------------------------------


def _parse_date(raw: object) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _json(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def load_context(
    conn: sqlite3.Connection, start: date, household_id: int = 1, *, assume_haul: bool = True
) -> Context:
    """Everything the rules need to plan or check from `start` on (reads only).

    With `assume_haul` the pantry also holds the usual haul assumed for `start`'s week when
    that week was planned from it and its shop still has no bill (P3, tech-design 6.8).
    """
    dishes: dict[int, Dish] = {}
    for row in conn.execute(
        "SELECT id, name_en, slots, main_items, side, repeat_gap_days, active, name_ta,"
        " needs_side, side_kind"
        " FROM dishes WHERE household_id = ? ORDER BY id",
        (household_id,),
    ):
        slots = _json(row[2], [])
        items = _json(row[3], [])
        dishes[row[0]] = Dish(
            id=row[0],
            name_en=row[1],
            slots=frozenset(s for s in slots if isinstance(s, str)),
            main_items=tuple(i for i in items if isinstance(i, str)),
            side=bool(row[4]),
            repeat_gap_days=int(row[5]),
            active=bool(row[6]),
            name_ta=row[7] or "",
            needs_side=row[8],
            side_kind=row[9],
        )
    items_by_name = {
        row[0]: Item(item=row[0], perishable=bool(row[1]), always_stocked=bool(row[2]))
        for row in conn.execute(
            "SELECT item, perishable, always_stocked FROM items WHERE household_id = ?",
            (household_id,),
        )
    }
    pantry = tuple(
        PantryItem(
            item=row[0],
            status=row[1],
            bought_on=_parse_date(row[2]),
            expires_on=_parse_date(row[3]),
        )
        for row in conn.execute(
            "SELECT item, status, bought_on, expires_on FROM pantry_items"
            " WHERE household_id = ? ORDER BY id",
            (household_id,),
        )
    )
    notes = tuple(
        Note(
            id=row[0],
            type=row[1],
            payload=p if isinstance(p := _json(row[2], {}), dict) else {},
            effective_from=_parse_date(row[3]),
            expires_on=_parse_date(row[4]),
        )
        for row in conn.execute(
            "SELECT id, type, payload, effective_from, expires_on FROM notes"
            " WHERE household_id = ? ORDER BY id",
            (household_id,),
        )
    )
    history = tuple(
        Meal(
            date=d,
            slot=row[1],
            position=int(row[2]),
            dish_id=int(row[3]),
            locked=bool(row[4]),
        )
        for row in conn.execute(
            "SELECT date, slot, position, dish_id, locked FROM meals"
            " WHERE household_id = ? AND date < ? AND status NOT IN ('skipped', 'replaced')"
            " ORDER BY date, slot, position",
            (household_id, start.isoformat()),
        )
        if (d := _parse_date(row[0])) is not None
    )
    if assume_haul:
        pantry = pantry + assumed_haul(conn, start, household_id)
    return Context(
        dishes=dishes,
        items=items_by_name,
        pantry=pantry,
        notes=notes,
        history=history,
        next_shop=next_sunday_after(start),
        as_of=start,
    )


# --- the shop and the usual haul (P3, tech-design 6.8) -------------------------------------
# A week planned with no bill for its shop assumes the usual weekly haul was bought on the
# shop day (prd 5.1 step 2). The assumed rows live only in a Context, never in pantry_items.

SHOP_BEFORE_DAYS = 1  # a bill dated from the Saturday before the shop ...
SHOP_AFTER_DAYS = 6  # ... to the end of the planned week counts for it
BILL_SOURCE = "photo"  # the veg-shop bill sent to the bot (prd 4.3); not notes or captures
PLAN_JOBS = ("week_plan", "plan_now")
_IST = timezone(timedelta(hours=5, minutes=30))  # app.clock.IST; rules never imports clock


def _ist_date(stamp: object) -> date | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(_IST).date()


def shop_bill(conn: sqlite3.Connection, shop: date, household_id: int = 1) -> str:
    """`bill`, `invalid` or `none`: the best state among purchases counting for `shop`."""
    low, high = shop - timedelta(days=SHOP_BEFORE_DAYS), shop + timedelta(days=SHOP_AFTER_DAYS)
    states: set[str] = set()
    for pid, state, purchased_on in conn.execute(
        "SELECT id, state, purchased_on FROM purchases"
        " WHERE household_id = ? AND deleted = 0 AND source = ?"
        " AND state IN ('valid', 'applied', 'invalid')",
        (household_id, BILL_SOURCE),
    ):
        dated = _parse_date(purchased_on)
        if dated is None:
            first = conn.execute(
                "SELECT server_ts FROM events WHERE type IN ('bill_uploaded', 'intake_extracted')"
                " AND json_extract(payload, '$.purchase_id') = ? ORDER BY server_ts LIMIT 1",
                (pid,),
            ).fetchone()
            dated = _ist_date(first[0]) if first else None
        if dated is not None and low <= dated <= high:
            states.add(str(state))
    if states & {"valid", "applied"}:
        return "bill"
    return "invalid" if "invalid" in states else "none"


def usual_haul_pantry(
    conn: sqlite3.Connection, shop: date, household_id: int = 1
) -> tuple[PantryItem, ...]:
    """One assumed in-stock row per distinct non-staple usual-haul item, bought on `shop`."""
    out: list[PantryItem] = []
    for item, shelf_days in conn.execute(
        "SELECT h.item, i.shelf_days FROM (SELECT DISTINCT item FROM usual_haul"
        " WHERE household_id = ?) h LEFT JOIN items i ON i.item = h.item"
        " WHERE coalesce(i.always_stocked, 0) = 0 ORDER BY h.item",
        (household_id,),
    ):
        expires = None if shelf_days is None else shop + timedelta(days=int(shelf_days))
        out.append(PantryItem(item=item, status=IN_STOCK, bought_on=shop, expires_on=expires))
    return tuple(out)


def planned_monday(start: date) -> date:
    """The Monday of `start`'s week; the next Monday when `start` is a Sunday."""
    if start.weekday() == 6:
        return start + timedelta(days=1)
    return start - timedelta(days=start.weekday())


def assumed_haul(
    conn: sqlite3.Connection, start: date, household_id: int = 1
) -> tuple[PantryItem, ...]:
    """The haul assumed for `start`'s week: only when the newest week plan for that week
    assumed it and its shop still has no bill (decision card, 11 Dec)."""
    monday = planned_monday(start)
    marks = ",".join("?" for _ in PLAN_JOBS)
    row = conn.execute(
        f"SELECT json_extract(inputs, '$.usual_haul') FROM plans WHERE household_id = ?"  # noqa: S608
        f" AND job IN ({marks}) AND json_extract(inputs, '$.monday') = ?"
        " ORDER BY version DESC LIMIT 1",
        (household_id, *PLAN_JOBS, monday.isoformat()),
    ).fetchone()
    if row is None or row[0] is None:
        return ()
    shop = monday - timedelta(days=1)
    if shop_bill(conn, shop, household_id) == "bill":
        return ()
    return usual_haul_pantry(conn, shop, household_id)


# --- pantry (rules 2 and 7) -----------------------------------------------------------------


def is_staple(ctx: Context, item: str) -> bool:
    found = ctx.items.get(item)
    return found is not None and found.always_stocked


def is_tracked_perishable(ctx: Context, item: str) -> bool:
    found = ctx.items.get(item)
    return found is not None and found.perishable and not found.always_stocked


def effective_expiry(ctx: Context, row: PantryItem, on: date) -> date | None:
    """Rule 7: a use_soon note on a tracked item pulls its expiry to 2 cook days out.

    The note counts only while it is in effect on `ctx.as_of` (or on `on` when `as_of` is
    None): it has an `effective_from` on or before that day, it is not cancelled on or before
    it, and its `expires_on` is NULL or on or after it (prd 5.2 rule 7: it ends when the note
    expires). Only rows bought on or before the note's `effective_from` move.
    """
    judged = ctx.as_of if ctx.as_of is not None else on
    expiry = row.expires_on
    if is_staple(ctx, row.item):
        return expiry
    for note in ctx.notes:
        if note.type != "use_soon" or note.item() != row.item or note.effective_from is None:
            continue
        if note.effective_from > judged or not note.is_open(judged):
            continue
        if row.bought_on is not None and row.bought_on > note.effective_from:
            continue
        soon = add_cook_days(note.effective_from, USE_SOON_COOK_DAYS)
        expiry = soon if expiry is None else min(expiry, soon)
    return expiry


def _bought_since(ctx: Context, item: str, since: date) -> bool:
    for row in ctx.pantry:
        if row.item != item or row.status != IN_STOCK:
            continue
        if row.bought_on is not None and row.bought_on >= since:
            return True
    return False


def is_marked_out(ctx: Context, item: str, d: date) -> bool:
    for note in ctx.notes:
        if note.type == "item_out" and note.item() == item and note.is_open(d):
            # With no effective_from, no row can be shown to be bought after it: still out.
            if note.effective_from is None or not _bought_since(ctx, item, note.effective_from):
                return True
    return False


def stock_expiry(ctx: Context, item: str, d: date) -> date | None:
    """The latest effective expiry among the item's rows usable on d (None: no expiry)."""
    best: date | None = None
    found = False
    for row in ctx.pantry:
        if row.item != item or row.status != IN_STOCK:
            continue
        exp = effective_expiry(ctx, row, d)
        if exp is None:
            return None
        if exp >= d:
            found = True
            best = exp if best is None else max(best, exp)
    if not found:
        raise LookupError(item)
    return best


def in_stock(ctx: Context, item: str, d: date) -> bool:
    """Rule 2: a staple unless marked out; a tracked item with a usable pantry row."""
    if is_marked_out(ctx, item, d):
        return False
    if is_staple(ctx, item):
        return True
    return has_stock_row(ctx, item, d)


def has_stock_row(ctx: Context, item: str, d: date) -> bool:
    """An `in_stock` pantry row for the item whose effective expiry is NULL or on/after d."""
    for row in ctx.pantry:
        if row.item == item and row.status == IN_STOCK:
            exp = effective_expiry(ctx, row, d)
            if exp is None or exp >= d:
                return True
    return False


# --- notes (rule 6) -------------------------------------------------------------------------


def _excluded_items(ctx: Context, d: date) -> set[str]:
    return {
        item
        for n in ctx.notes
        if n.type == "exclude_item" and n.is_open(d) and (item := n.item()) is not None
    }


def _excluded_dishes(ctx: Context, d: date) -> set[int]:
    return {
        dish_id
        for n in ctx.notes
        if n.type == "exclude_dish" and n.is_open(d) and (dish_id := n.dish_id()) is not None
    }


# --- per-meal rules -------------------------------------------------------------------------


def _meal_violations(
    ctx: Context, day: date, slot: str, position: int, dish_id: int
) -> list[Violation]:
    def v(rule: int, code: str, item: str | None = None) -> Violation:
        return Violation(rule, code, day, slot, position, dish_id, item)

    dish = ctx.dishes.get(dish_id)
    if dish is None:
        return [v(1, "not_in_catalog")]
    out: list[Violation] = []
    if not dish.active:
        out.append(v(1, "inactive"))
    for item in dish.main_items:
        if not in_stock(ctx, item, day):
            out.append(v(2, "not_in_stock", item))
    if slot not in dish.slots:
        out.append(v(5, "wrong_slot"))
    excluded = _excluded_items(ctx, day)
    for item in dish.main_items:
        if item in excluded:
            out.append(v(6, "excluded_item", item))
    if dish_id in _excluded_dishes(ctx, day):
        out.append(v(6, "excluded_dish"))
    return out


_SLOT_ORDER = {s: i for i, s in enumerate(SLOTS)}


def _order(m: Meal) -> tuple[date, int, int]:
    return (m.date, _SLOT_ORDER.get(m.slot, len(SLOTS)), m.position)


def _gap_broken(ctx: Context, dish_id: int, earlier: date, later: date) -> bool:
    dish = ctx.dishes.get(dish_id)
    gap = dish.gap if dish is not None else DEFAULT_GAP
    return cook_days_between(earlier, later) < gap


def _repeats(ctx: Context, meal: Meal, others: Iterable[Meal]) -> bool:
    """True if `meal` comes within its dish's gap after any of `others` (same dish)."""
    for other in others:
        if other.dish_id != meal.dish_id or other is meal:
            continue
        if _order(other) < _order(meal) and _gap_broken(ctx, meal.dish_id, other.date, meal.date):
            return True
    return False


def check(meals: Sequence[Meal], ctx: Context) -> list[Violation]:
    """Every hard-rule violation in `meals` (an empty list: all rules pass)."""
    out: list[Violation] = []
    ordered = sorted(meals, key=_order)
    for meal in ordered:
        out.extend(_meal_violations(ctx, meal.date, meal.slot, meal.position, meal.dish_id))
        if _repeats(ctx, meal, (*ctx.history, *ordered)):
            out.append(
                Violation(3, "repeat_gap", meal.date, meal.slot, meal.position, meal.dish_id)
            )
    out.extend(_perishable_violations(meals, ctx))
    out.extend(_composition_violations(meals, ctx))
    return out


# --- rule 8 (meal composition, P2) ----------------------------------------------------------

MAX_SIDES = 2  # prd 3: an untagged main takes up to 2 sides


def _composition_violations(meals: Sequence[Meal], ctx: Context) -> list[Violation]:
    """Rule 8: a main with `needs_side` has exactly one side, of that kind; an untagged main
    has at most 2 sides. One violation per slot, on the main."""
    by_slot: dict[tuple[date, str], list[Meal]] = {}
    for m in meals:
        by_slot.setdefault((m.date, m.slot), []).append(m)
    out: list[Violation] = []
    for (day, slot), group in sorted(by_slot.items(), key=lambda kv: _order(kv[1][0])):
        main = next((m for m in group if m.position == 0), None)
        dish = ctx.dishes.get(main.dish_id) if main is not None else None
        if main is None or dish is None:
            continue
        sides = [ctx.dishes.get(m.dish_id) for m in group if m.position > 0]
        code = None
        if dish.needs_side is not None:
            if not sides:
                code = "missing_side"
            elif len(sides) != 1 or sides[0] is None or sides[0].side_kind != dish.needs_side:
                code = "wrong_side"
        elif len(sides) > MAX_SIDES:
            code = "wrong_side"
        if code is not None:
            out.append(Violation(8, code, day, slot, 0, main.dish_id))
    return out


# --- rule 4 ---------------------------------------------------------------------------------


def _usable(ctx: Context, item: str, d: date) -> bool:
    """Some active dish uses the item and no exclude_item note on it is open on d."""
    if item in _excluded_items(ctx, d):
        return False
    return any(dish.active and item in dish.main_items for dish in ctx.dishes.values())


def owed_perishables(ctx: Context, first: date, last: date) -> dict[str, date]:
    """Rule 4: tracked perishables in stock on `first` that expire in [first, last] and
    before the next shop, mapped to their effective expiry (the date they must be used by)."""
    owed: dict[str, date] = {}
    for row in ctx.pantry:
        item = row.item
        if row.status != IN_STOCK or not is_tracked_perishable(ctx, item):
            continue
        if item in owed or not in_stock(ctx, item, first):
            continue
        try:
            expiry = stock_expiry(ctx, item, first)
        except LookupError:
            continue
        if expiry is None or not (first <= expiry <= last) or expiry >= ctx.next_shop:
            continue
        if _usable(ctx, item, expiry):
            owed[item] = expiry
    return owed


def _perishable_violations(meals: Sequence[Meal], ctx: Context) -> list[Violation]:
    if not meals:
        return []
    first = min(m.date for m in meals)
    last = max(m.date for m in meals)
    out: list[Violation] = []
    for item, expiry in sorted(owed_perishables(ctx, first, last).items()):
        used = any(
            first <= m.date <= expiry
            and (dish := ctx.dishes.get(m.dish_id)) is not None
            and item in dish.main_items
            for m in meals
        )
        if not used:
            out.append(Violation(4, "perishable_unused", item=item))
    return out


# --- candidates and score (prd 5.3 steps 1 and 3) -------------------------------------------


def candidates(
    ctx: Context, day: date, slot: str, meals: Sequence[Meal], *, side: bool = False
) -> list[int]:
    """Dish ids (ascending) passing rules 1, 2, 3, 5 and 6 for (day, slot), given `meals`;
    a main tagged `needs_side` also needs a side candidate of its kind (rule 8)."""
    position = 1 if side else 0
    chosen = (*ctx.history, *meals)
    out: list[int] = []
    side_kinds: set[str | None] | None = None  # kinds with a side candidate (rule 8)
    for dish_id in sorted(ctx.dishes):
        dish = ctx.dishes[dish_id]
        if dish.side != side:
            continue
        if _meal_violations(ctx, day, slot, position, dish_id):
            continue
        if any(
            m.dish_id == dish_id
            and cook_days_between(min(m.date, day), max(m.date, day)) < dish.gap
            for m in chosen
        ):
            continue
        if not side and dish.needs_side is not None:
            if side_kinds is None:
                side_kinds = {
                    ctx.dishes[s].side_kind for s in candidates(ctx, day, slot, meals, side=True)
                }
            if dish.needs_side not in side_kinds:
                continue
        out.append(dish_id)
    return out


_NEVER = 10_000  # cook days since "never cooked": ranks above any real gap


def score(ctx: Context, dish_id: int, day: date, meals: Sequence[Meal]) -> tuple[int, int, int]:
    """Larger is better: (has an urgent perishable, -fewest cook days left, days since last)."""
    dish = ctx.dishes[dish_id]
    week_start = day - timedelta(days=day.weekday())
    used = {
        item
        for m in meals
        if week_start <= m.date and (d := ctx.dishes.get(m.dish_id)) is not None
        for item in d.main_items
    }
    best_left: int | None = None
    for item in dish.main_items:
        if item in used or not is_tracked_perishable(ctx, item) or not in_stock(ctx, item, day):
            continue
        try:
            expiry = stock_expiry(ctx, item, day)
        except LookupError:
            continue
        if expiry is None or expiry >= ctx.next_shop:
            continue
        left = cook_days_between(day, expiry)
        best_left = left if best_left is None else min(best_left, left)
    last = [m.date for m in (*ctx.history, *meals) if m.dish_id == dish_id and m.date <= day]
    since = cook_days_between(max(last), day) if last else _NEVER
    if best_left is None:
        return (0, 0, since)
    return (1, -best_left, since)
