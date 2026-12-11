"""Seed import: the dish catalog, the usual-haul list (issue F4) and the items list (F6),
tech-design 4.1.

All three come from JSON files Kirushanth keeps in private project files; the repo holds only
synthetic fixtures. `check_files` validates without touching a database; `import_files`
validates every file first and then writes them all in one transaction, so a bad file
leaves the database as it was. `scripts/import_catalog.py` is the command line.

Messages name the file, the entry number (from 1), the dish name when there is one and the
field, never the field's value, so a check run's output holds no catalog text beyond names.
Items lines never print the item name either (it is the value of the `item` field).
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app import db

SLOTS = ("lunch", "dinner")
MAX_SHELF_DAYS = 3650  # ten years; a larger number is a typo (and overflows SQLite)
SIDE_KINDS = ("veg", "curry", "chutney")  # prd 5.2 rule 8 (P2)


@dataclass(frozen=True)
class Dish:
    name_en: str
    name_ta: str
    slots: list[str]
    main_items: list[str]
    repeat_gap_days: int
    side: bool = False
    photo_path: str | None = None
    active: bool = True
    needs_side: str | None = None
    side_kind: str | None = None


@dataclass(frozen=True)
class HaulEntry:
    item: str
    qty: float
    unit: str


@dataclass(frozen=True)
class Item:
    item: str
    category: str | None = None
    shelf_days: int | None = None
    perishable: bool = False
    always_stocked: bool = False


@dataclass
class Parsed:
    """What a set of files holds once checked; `errors` empty means it can be imported.

    `dish_refs` and `haul_refs` remember where each dish and haul entry came from, so the
    item reference check (F6) can name the file and entry without printing the item."""

    dishes: list[Dish] = field(default_factory=list)
    haul: list[HaulEntry] | None = None
    items: list[Item] | None = None
    errors: list[str] = field(default_factory=list)
    dish_refs: list[tuple[str, Dish]] = field(default_factory=list)
    haul_refs: list[tuple[str, HaulEntry]] = field(default_factory=list)


KINDS = ("dishes", "usual_haul", "items")


def _text(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _number(value: Any) -> bool:
    # Python's JSON parser accepts Infinity and NaN; neither is a quantity.
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _where(path: Path, n: int, name: str | None) -> str:
    who = f" ({name})" if name else ""
    return f"{path}: entry {n}{who}"


def _check_dish(path: Path, n: int, raw: Any, seen: set[str], out: Parsed) -> None:
    if not isinstance(raw, dict):
        out.errors.append(f"{_where(path, n, None)}: entry is not an object")
        return
    # Stored names are stripped, so compare and report the stripped name ("Foo " is "Foo").
    name = raw["name_en"].strip() if _text(raw.get("name_en")) else None
    where = _where(path, n, name)
    problems: list[str] = []

    def need(key: str, ok: bool, what: str) -> None:
        if key not in raw:
            problems.append(f"{where}: {key} missing")
        elif not ok:
            problems.append(f"{where}: {key} invalid ({what})")

    need("name_en", name is not None, "must be non-empty text")
    if name is not None:
        if name in seen:
            problems.append(f"{where}: name_en repeats an earlier dish in this file")
        seen.add(name)
    need("name_ta", _text(raw.get("name_ta")), "must be non-empty text")
    slots = raw.get("slots")
    need(
        "slots",
        isinstance(slots, list) and bool(slots) and all(s in SLOTS for s in slots),
        "must be a non-empty list of lunch and/or dinner",
    )
    items = raw.get("main_items")
    need(
        "main_items",
        isinstance(items, list) and bool(items) and all(_text(i) for i in items),
        "must be a non-empty list of non-empty item names",
    )
    gap = raw.get("repeat_gap_days")
    gap_ok = isinstance(gap, int) and not isinstance(gap, bool) and gap >= 1
    need("repeat_gap_days", gap_ok, "must be a whole number, 1 or more")
    if "side" in raw and not isinstance(raw["side"], bool):
        problems.append(f"{where}: side invalid (must be true or false)")
    if "active" in raw and not isinstance(raw["active"], bool):
        problems.append(f"{where}: active invalid (must be true or false)")
    is_side = raw.get("side", False) is True
    for key, wrong_role in (("needs_side", True), ("side_kind", False)):
        value = raw.get(key)
        if value is None:
            continue
        if value not in SIDE_KINDS:
            problems.append(f"{where}: {key} invalid (must be veg, curry, chutney or null)")
        elif is_side == wrong_role:
            role = "a side" if wrong_role else "a main"
            problems.append(f"{where}: {key} invalid (not allowed on {role})")
    photo = raw.get("photo_path")
    if photo is not None and not _text(photo):
        problems.append(f"{where}: photo_path invalid (must be text or null)")
    unknown = sorted(set(raw) - set(Dish.__dataclass_fields__))
    if unknown:
        problems.append(f"{where}: unknown field {', '.join(unknown)}")

    if problems:
        out.errors.extend(problems)
        return
    # Checked above: slots and items are lists of text, gap a whole number (bool excluded,
    # since bool is an int subclass in Python and true/false is not a gap).
    assert name is not None and isinstance(slots, list) and isinstance(items, list)  # noqa: S101
    assert isinstance(gap, int)  # noqa: S101
    dish = Dish(
        name_en=name,
        name_ta=raw["name_ta"].strip(),
        slots=list(dict.fromkeys(slots)),
        main_items=[i.strip() for i in items],
        repeat_gap_days=gap,
        side=raw.get("side", False),
        photo_path=photo,
        active=raw.get("active", True),
        needs_side=raw.get("needs_side"),
        side_kind=raw.get("side_kind"),
    )
    out.dishes.append(dish)
    out.dish_refs.append((where, dish))


def _check_haul_entry(
    path: Path,
    n: int,
    raw: Any,
    out: list[HaulEntry],
    errors: list[str],
    refs: list[tuple[str, HaulEntry]],
) -> None:
    where = _where(path, n, None)
    if not isinstance(raw, dict):
        errors.append(f"{where}: entry is not an object")
        return
    problems: list[str] = []
    for key, ok, what in (
        ("item", _text(raw.get("item")), "must be non-empty text"),
        ("qty", _number(raw.get("qty")) and raw.get("qty", 0) > 0, "must be a number above 0"),
        ("unit", _text(raw.get("unit")), "must be non-empty text"),
    ):
        if key not in raw:
            problems.append(f"{where}: {key} missing")
        elif not ok:
            problems.append(f"{where}: {key} invalid ({what})")
    unknown = sorted(set(raw) - {"item", "qty", "unit"})
    if unknown:
        problems.append(f"{where}: unknown field {', '.join(unknown)}")
    if not problems and any(e.item == raw["item"].strip() for e in out):
        problems.append(f"{where}: item repeats an earlier entry in this file")
    if problems:
        errors.extend(problems)
        return
    entry = HaulEntry(raw["item"].strip(), float(raw["qty"]), raw["unit"].strip())
    out.append(entry)
    refs.append((where, entry))


def _check_item(
    path: Path, n: int, raw: Any, seen: set[str], out: list[Item], errors: list[str]
) -> None:
    """One entry of an items file (F6). Problem lines never print the item name."""
    where = _where(path, n, None)
    if not isinstance(raw, dict):
        errors.append(f"{where}: entry is not an object")
        return
    problems: list[str] = []
    if "item" not in raw:
        problems.append(f"{where}: item missing")
    elif not _text(raw["item"]):
        problems.append(f"{where}: item invalid (must be non-empty text)")
    category = raw.get("category")
    if category is not None and not _text(category):
        problems.append(f"{where}: category invalid (must be non-empty text or null)")
    shelf = raw.get("shelf_days")
    shelf_ok = shelf is None or (
        isinstance(shelf, int) and not isinstance(shelf, bool) and 0 <= shelf <= MAX_SHELF_DAYS
    )
    if not shelf_ok:
        problems.append(f"{where}: shelf_days invalid (must be a whole number, 0 to 3650, or null)")
    for key in ("perishable", "always_stocked"):
        if key in raw and not isinstance(raw[key], bool):
            problems.append(f"{where}: {key} invalid (must be true or false)")
    unknown = sorted(set(raw) - set(Item.__dataclass_fields__))
    if unknown:
        problems.append(f"{where}: unknown field {', '.join(unknown)}")
    if not problems:
        name = raw["item"].strip()
        if name in seen:
            problems.append(f"{where}: item repeats an earlier entry in this file")
        seen.add(name)
    if problems:
        errors.extend(problems)
        return
    out.append(
        Item(
            item=raw["item"].strip(),
            category=category.strip() if isinstance(category, str) else None,
            shelf_days=shelf,
            perishable=raw.get("perishable", False),
            always_stocked=raw.get("always_stocked", False),
        )
    )


def check_item_refs(parsed: Parsed, known: set[str] | None) -> list[str]:
    """F6 (🆕 proposed, tech-design 4.1): every dish main item and usual-haul item must be a
    known item. `known` is the items in the run plus those in the database; None means
    there are none anywhere, and then nothing is checked (F4's behaviour)."""
    if known is None:
        return []
    problems: list[str] = []
    for where, dish in parsed.dish_refs:
        if any(i not in known for i in dish.main_items):
            problems.append(f"{where}: main_items invalid (names an item not in items)")
    for where, entry in parsed.haul_refs if parsed.haul is not None else []:
        if entry.item not in known:
            problems.append(f"{where}: item invalid (not in items)")
    return problems


def _known_items(parsed: Parsed, db_items: set[str] | None = None) -> set[str] | None:
    if parsed.items is None and not db_items:
        return None
    return {i.item for i in parsed.items or []} | (db_items or set())


def check_files(
    paths: list[Path], db_items: set[str] | None = None, *, refs: bool = True
) -> Parsed:
    """Read and validate every file; never opens a database. `db_items` are the items
    already in the database (import only), for the item reference check; `refs=False`
    leaves that check out (the import's first pass, before it has read the database)."""
    out = Parsed()
    items_broken = False  # an items file with problems: its names can't be the reference
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            out.errors.append(f"{path}: cannot read file ({exc.strerror or 'read error'})")
            continue
        except (UnicodeDecodeError, json.JSONDecodeError):
            out.errors.append(f"{path}: not valid UTF-8 JSON")
            continue
        if not isinstance(data, dict):
            out.errors.append(
                f"{path}: top level must be an object with dishes, usual_haul or items"
            )
            continue
        kinds = [k for k in KINDS if k in data]
        extra = sorted(set(data) - set(KINDS))
        if len(kinds) != 1 or extra:
            out.errors.append(
                f"{path}: top level must have exactly one key, dishes, usual_haul or items"
            )
            continue
        entries = data[kinds[0]]
        if not isinstance(entries, list):
            out.errors.append(f"{path}: {kinds[0]} must be a list")
            items_broken = items_broken or kinds[0] == "items"
            continue
        if kinds[0] == "dishes":
            seen_names: set[str] = set()  # unique within a file (tech-design 4.1)
            for n, raw in enumerate(entries, start=1):
                _check_dish(path, n, raw, seen_names, out)
        elif kinds[0] == "items":
            # Unique within a file; across files in one run the later file wins (as dishes).
            seen_items: set[str] = set()
            items: list[Item] = []
            item_errors: list[str] = []
            for n, raw in enumerate(entries, start=1):
                _check_item(path, n, raw, seen_items, items, item_errors)
            out.errors.extend(item_errors)
            out.items = (out.items or []) + items
            items_broken = items_broken or bool(item_errors)
        else:
            if out.haul is not None:
                out.errors.append(f"{path}: more than one usual_haul file given")
                continue
            haul: list[HaulEntry] = []
            errors: list[str] = []
            for n, raw in enumerate(entries, start=1):
                _check_haul_entry(path, n, raw, haul, errors, out.haul_refs)
            out.errors.extend(errors)
            out.haul = haul
    if refs and not items_broken:
        out.errors.extend(check_item_refs(out, _known_items(out, db_items)))
    return out


def write(conn: sqlite3.Connection, parsed: Parsed) -> None:
    """Write checked data in one transaction: upsert items and dishes by name, replace the
    usual haul. Items missing from the file are left alone (aliases and pantry rows point
    at them), never deleted."""
    if parsed.errors:
        raise ValueError("refusing to write data that failed its check")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for it in parsed.items or []:
            conn.execute(
                "INSERT INTO items (item, category, shelf_days, perishable, always_stocked)"
                " VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (item) DO UPDATE SET category = excluded.category, "
                "shelf_days = excluded.shelf_days, perishable = excluded.perishable, "
                "always_stocked = excluded.always_stocked",
                (it.item, it.category, it.shelf_days, int(it.perishable), int(it.always_stocked)),
            )
        for d in parsed.dishes:
            conn.execute(
                "INSERT INTO dishes (name_en, name_ta, slots, main_items, side, "
                "repeat_gap_days, photo_path, active, needs_side, side_kind)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (name_en) DO UPDATE SET name_ta = excluded.name_ta, "
                "slots = excluded.slots, main_items = excluded.main_items, "
                "side = excluded.side, repeat_gap_days = excluded.repeat_gap_days, "
                "photo_path = excluded.photo_path, active = excluded.active, "
                "needs_side = excluded.needs_side, side_kind = excluded.side_kind",
                (
                    d.name_en,
                    d.name_ta,
                    json.dumps(d.slots, ensure_ascii=False),
                    json.dumps(d.main_items, ensure_ascii=False),
                    int(d.side),
                    d.repeat_gap_days,
                    d.photo_path,
                    int(d.active),
                    d.needs_side,
                    d.side_kind,
                ),
            )
        if parsed.haul is not None:
            conn.execute("DELETE FROM usual_haul")
            conn.executemany(
                "INSERT INTO usual_haul (item, qty, unit) VALUES (?, ?, ?)",
                [(e.item, e.qty, e.unit) for e in parsed.haul],
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def import_files(db_path: Path, paths: list[Path]) -> Parsed:
    """Check every file; only if all pass, migrate the database and write them.

    The files are checked once without the database and without the item reference check
    (so a malformed file never creates or migrates one), then again with the reference
    check against the run's items plus those already stored (F6)."""
    parsed = check_files(paths, refs=False)
    if parsed.errors:
        return parsed
    db.migrate(db_path)
    conn = db.connect(db_path)
    try:
        stored = {r[0] for r in conn.execute("SELECT item FROM items")}
        parsed = check_files(paths, stored)
        if parsed.errors:
            return parsed
        write(conn, parsed)
    finally:
        conn.close()
    return parsed
