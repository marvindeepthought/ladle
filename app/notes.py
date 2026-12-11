"""Household notes: parse, add, expire, cancel (P6, tech-design 6.4, prd 5.5).

A note is free text the household sends the bot ("no beans", "out of milk", "carrots going
soft"). The model turns it into a typed `ParsedNote`; code checks it (`check_note`) and stores
it (`add_note`). A note is *open* on a day by the words shared with P1 and S1 (tech-design
6.3, `rules.Note.is_open`), so it simply stops applying after `expires_on`: there is no expiry
job. Cancelling writes `payload.cancelled_on`; nothing is ever deleted (prd 5.9).

Nothing here commits: the caller owns the transaction, and every write records its event
(`note_added`, `note_cancelled`) in it. The household's words stay in `notes.text`; they never
reach an event (prd 8.6) and reach the model only inside an escaped `<data>` block.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from app import __version__, clock, events, intake, rules
from app import llm as app_llm

NOTE_TYPES = (
    "exclude_item",
    "exclude_dish",
    "item_out",
    "item_bought",
    "use_soon",
    "event",
    "other",
)
EVENT_KINDS = ("guests", "eating_out", "fast")
NOTE_DAYS = 7  # prd 5.5: a note with no date is open for 7 days, the day it was added included
ITEM_MAX = 80
UNIT_MAX = 20
ROLES = ("k", "w")
PURPOSE = "note_parse"
PROMPT = "parse_note"
SOURCE = "note"  # purchases.source of a note purchase (S1 counts it in spend)

_ITEM_TYPES = frozenset({"exclude_item", "item_out", "use_soon", "item_bought"})

REFUSALS: dict[str, str] = {
    "unknown_type": "I can't tell what kind of note that is.",
    "date_past": "That date has already passed.",
    "missing_item": "Which item is the note about?",
    "unknown_dish": "I can't find that dish in the catalog.",
    "bad_qty": "The quantity needs to be a number above 0.",
    "bad_price": "The price needs to be a number above 0.",
    "missing_date": "Which day is it for?",
    "bad_kind": "An event note is for guests, eating out or a fast.",
    "staple": (
        "That item is always stocked, so a use-soon note doesn't apply;"
        " use-soon is for vegetables and fruits."
    ),
    "not_found": "I can't find that note.",
    "not_open": "That note is no longer open.",
    "bought": "A bought note can't be cancelled; correct its bill line instead.",
}


class NoteRefused(ValueError):
    """The note can't be stored (or cancelled); `.reason` is code-written text for the reply."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.reason = REFUSALS[code]
        super().__init__(code)


@dataclass(frozen=True)
class ParsedNote:
    type: str
    item: str | None = None
    dish_id: int | None = None
    date: date | None = None
    qty: float | None = None
    unit: str | None = None
    price: float | None = None
    kind: str | None = None
    source: str = "given"  # model, fallback, keyword or given


@dataclass(frozen=True)
class Added:
    note_id: int
    purchase_id: int | None = None
    pantry_rows: int = 0
    cancelled: tuple[int, ...] = ()


@dataclass(frozen=True)
class OpenNote:
    id: int
    type: str
    text: str
    payload: dict[str, Any]
    effective_from: date | None
    expires_on: date | None


# --- helpers ---------------------------------------------------------------------------


def _today(today: date | None) -> date:
    return today if today is not None else clock.now_ist().date()


def _check_role(role: str) -> None:
    if role not in ROLES:
        raise ValueError("role must be k or w")


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _iso(value: object) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _event(conn: sqlite3.Connection, type_: str, note_id: int, parsed_type: str) -> None:
    events.record(
        conn,
        {
            "event_id": str(uuid.uuid4()),
            "type": type_,
            "device_role": "household",
            "app_version": __version__,
            "device_ts": clock.now().isoformat(timespec="milliseconds"),
            "payload": {"note_id": note_id, "parsed_type": parsed_type},
        },
    )


def _items(conn: sqlite3.Connection) -> dict[str, tuple[bool, str | None]]:
    """item -> (always_stocked, category)."""
    return {
        str(item): (bool(stocked), category)
        for item, stocked, category in conn.execute(
            "SELECT item, always_stocked, category FROM items"
        ).fetchall()
    }


def _canonical(item: str, known: Sequence[str]) -> str:
    folded = item.casefold()
    for name in known:
        if name.casefold() == folded:
            return name
    return item


# --- check and store -------------------------------------------------------------------


def check_note(
    conn: sqlite3.Connection, parsed: ParsedNote, today: date | None = None
) -> ParsedNote:
    """The note as it will be stored, or `NoteRefused`. Reads only."""
    day = _today(today)
    if parsed.type not in NOTE_TYPES:
        raise NoteRefused("unknown_type")
    if parsed.date is not None and parsed.date < day:
        raise NoteRefused("date_past")
    note = parsed
    if parsed.type in _ITEM_TYPES:
        item = _text(parsed.item)
        if item is None or len(item) > ITEM_MAX:
            raise NoteRefused("missing_item")
        items = _items(conn)
        item = _canonical(item, list(items))
        note = replace(note, item=item)
        if parsed.type == "use_soon" and items.get(item, (False, None))[0]:
            raise NoteRefused("staple")
    if parsed.type == "exclude_dish":
        dish_id = parsed.dish_id
        if (
            not isinstance(dish_id, int)
            or isinstance(dish_id, bool)
            or conn.execute("SELECT 1 FROM dishes WHERE id = ?", (dish_id,)).fetchone() is None
        ):
            raise NoteRefused("unknown_dish")
    if parsed.type == "item_bought":
        qty = _positive(parsed.qty)
        if qty is None:
            raise NoteRefused("bad_qty")
        price = _positive(parsed.price)
        if price is None:
            raise NoteRefused("bad_price")
        unit = _text(parsed.unit)
        note = replace(note, qty=qty, price=price, unit=unit[:UNIT_MAX] if unit else None)
    if parsed.type == "event":
        if parsed.date is None:
            raise NoteRefused("missing_date")
        if parsed.kind is not None and parsed.kind not in EVENT_KINDS:
            raise NoteRefused("bad_kind")
    return note


def _payload(note: ParsedNote) -> dict[str, Any]:
    if note.type in ("exclude_item", "item_out", "use_soon"):
        return {"item": note.item}
    if note.type == "exclude_dish":
        return {"dish_id": note.dish_id}
    if note.type == "item_bought":
        return {"item": note.item, "qty": note.qty, "unit": note.unit, "price": note.price}
    if note.type == "event":
        return {"date": note.date.isoformat() if note.date else None, "kind": note.kind}
    return {}


def _note_purchase(conn: sqlite3.Connection, note: ParsedNote, day: date) -> tuple[int, int]:
    """Ledger line (+ pantry row for a tracked catalog item) through I1's fan-out."""
    if note.item is None or note.price is None:  # check_note guarantees both
        raise NoteRefused("missing_item" if note.item is None else "bad_price")
    category = _items(conn).get(note.item, (False, None))[1]
    purchase_id = intake.new_purchase(conn, source=SOURCE)
    intake.save_extraction(
        conn,
        purchase_id,
        intake.Extraction(
            store=None,
            purchased_on=day.isoformat(),
            order_ref=None,
            total=note.price,
            lines=[
                intake.Line(
                    raw_name=note.item,
                    qty=note.qty,
                    unit=note.unit,
                    price=note.price,
                    item=note.item,
                    category=category,
                )
            ],
        ),
    )
    # A code-made bill has nothing to check: no intake_extracted event, no duplicate check.
    conn.execute("UPDATE purchases SET state = 'valid' WHERE id = ?", (purchase_id,))
    return purchase_id, intake.apply_purchase(conn, purchase_id)


def _set_cancelled(
    conn: sqlite3.Connection, note_id: int, payload: dict[str, Any], day: date
) -> None:
    payload = {**payload, "cancelled_on": day.isoformat()}
    conn.execute(
        "UPDATE notes SET payload = ? WHERE id = ?",
        (json.dumps(payload, separators=(",", ":")), note_id),
    )


def add_note(
    conn: sqlite3.Connection,
    parsed: ParsedNote,
    *,
    text: str,
    role: str,
    today: date | None = None,
) -> Added:
    """Check and store one note with its `note_added` event; never commits."""
    _check_role(role)
    day = _today(today)
    note = check_note(conn, parsed, day)
    expires_on = note.date if note.date is not None else day + timedelta(days=NOTE_DAYS - 1)

    purchase_id: int | None = None
    pantry_rows = 0
    payload = _payload(note)
    if note.type == "item_bought":
        purchase_id, pantry_rows = _note_purchase(conn, note, day)
        payload["purchase_id"] = purchase_id

    cur = conn.execute(
        "INSERT INTO notes (text, type, payload, effective_from, expires_on, created_by_role)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            text,
            note.type,
            json.dumps(payload, separators=(",", ":")),
            day.isoformat(),
            expires_on.isoformat(),
            role,
        ),
    )
    note_id = int(cur.lastrowid or 0)
    _event(conn, "note_added", note_id, note.type)

    cancelled: list[int] = []
    if note.type == "item_bought":
        # Bought again: open item_out notes on this item end today (prd 5.2 rule 2).
        for other in _open(conn, day):
            named = other.payload.get("item")
            if (
                other.type == "item_out"
                and isinstance(named, str)
                and note.item is not None
                and named.casefold() == note.item.casefold()
            ):
                _set_cancelled(conn, other.id, other.payload, day)
                _event(conn, "note_cancelled", other.id, other.type)
                cancelled.append(other.id)
    return Added(note_id, purchase_id, pantry_rows, tuple(cancelled))


def cancel_note(
    conn: sqlite3.Connection, note_id: int, *, role: str, today: date | None = None
) -> None:
    """End an open note from today on (payload.cancelled_on); never deletes or commits."""
    _check_role(role)
    day = _today(today)
    row = conn.execute(
        "SELECT id, type, text, payload, effective_from, expires_on FROM notes WHERE id = ?",
        (note_id,),
    ).fetchone()
    if row is None:
        raise NoteRefused("not_found")
    note = _row_note(row)
    if not _rules_note(note).is_open(day):
        raise NoteRefused("not_open")
    if note.type == "item_bought":
        # Its purchase is in the ledger, spend and pantry; a wrong one is fixed as a bill line.
        raise NoteRefused("bought")
    _set_cancelled(conn, note.id, note.payload, day)
    _event(conn, "note_cancelled", note.id, note.type)


# --- reading ---------------------------------------------------------------------------


def _row_note(row: Sequence[Any]) -> OpenNote:
    try:
        payload = json.loads(row[3]) if row[3] else {}
    except ValueError:
        payload = {}
    return OpenNote(
        id=int(row[0]),
        type=str(row[1]),
        text=str(row[2]),
        payload=payload if isinstance(payload, dict) else {},
        effective_from=_iso(row[4]),
        expires_on=_iso(row[5]),
    )


def _rules_note(note: OpenNote) -> rules.Note:
    return rules.Note(note.id, note.type, note.payload, note.effective_from, note.expires_on)


def _open(conn: sqlite3.Connection, on: date, household_id: int = 1) -> list[OpenNote]:
    rows = conn.execute(
        "SELECT id, type, text, payload, effective_from, expires_on FROM notes"
        " WHERE household_id = ? ORDER BY id",
        (household_id,),
    ).fetchall()
    return [n for n in map(_row_note, rows) if _rules_note(n).is_open(on)]


def open_notes(
    conn: sqlite3.Connection, on: date | None = None, household_id: int = 1
) -> list[OpenNote]:
    """Notes open on `on` (default today, IST), by id (show_notes, B2's context)."""
    return _open(conn, _today(on), household_id)


# --- parse: model ----------------------------------------------------------------------

Caller = Callable[..., Any]


def _output_format() -> dict[str, Any]:
    # Strict schema with no unions or optional fields (B2's API limits): "" and 0 mean unset.
    return {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": list(NOTE_TYPES)},
                "item": {"type": "string"},
                "dish": {"type": "string"},
                "date": {"type": "string"},
                "unit": {"type": "string"},
                "qty": {"type": "number"},
                "price": {"type": "number"},
                "kind": {"type": "string", "enum": [*EVENT_KINDS, ""]},
            },
            "required": ["type", "item", "dish", "date", "unit", "qty", "price", "kind"],
            "additionalProperties": False,
        },
    }


def _messages(
    text: str, today: date, items: Sequence[str], dishes: Mapping[int, str]
) -> list[dict[str, Any]]:
    data = json.dumps(
        {
            "today": f"{today.isoformat()} {today.strftime('%A')}",
            "items": list(items),
            "dishes": list(dishes.values()),
            "note": text,
        },
        ensure_ascii=False,
    )
    # Escape angle brackets so a note can't close the data block (still valid JSON).
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    return [{"role": "user", "content": f"<data>\n{data}\n</data>"}]


def _message_json(message: Any) -> dict[str, Any] | None:
    if getattr(message, "stop_reason", None) in ("refusal", "max_tokens"):
        return None
    text = "".join(
        getattr(b, "text", "") or ""
        for b in getattr(message, "content", None) or []
        if getattr(b, "type", None) == "text"
    )
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _usable(note: ParsedNote, today: date) -> ParsedNote:
    """`other` unless the note has what its type needs (check_note without the DB checks)."""
    other = ParsedNote("other", source=note.source)
    if note.type not in NOTE_TYPES:
        return other
    if note.type in _ITEM_TYPES and (note.item is None or len(note.item) > ITEM_MAX):
        return other
    if note.type == "exclude_dish" and note.dish_id is None:
        return other
    if note.type == "item_bought" and (note.qty is None or note.price is None):
        return other
    if note.type == "event" and note.date is None:
        return other
    if note.date is not None and note.date < today:
        return other
    return note


def parse_note(
    call: Caller,
    text: str,
    today: date,
    *,
    items: Sequence[str],
    dishes: Mapping[int, str],
) -> ParsedNote:
    """One model call; code re-checks the answer. CapExceeded / LLMError are raised."""
    result = call(_messages(text, today, items, dishes), output_format=_output_format())
    out = _message_json(result.message)
    if out is None:
        return ParsedNote("other", source="model")
    note_type = str(out.get("type", "")).strip().lower()
    if note_type not in NOTE_TYPES:
        return ParsedNote("other", source="model")
    # Only a catalog item is kept: the model's own words never reach a reply (16.5).
    typed = _text(out.get("item"))
    item = None if typed is None else _canonical(typed, items)
    if item is not None and item not in items:
        item = None
    dish_name = (_text(out.get("dish")) or "").casefold()
    dish_id = next((i for i, n in dishes.items() if n.strip().casefold() == dish_name), None)
    when = _iso(out.get("date"))
    if when is not None and when < today:
        when = None
    kind = str(out.get("kind", "") or "").strip().lower() or None
    if kind not in EVENT_KINDS:
        kind = None
    unit = _text(out.get("unit"))
    note = ParsedNote(
        note_type,
        item=item,
        dish_id=dish_id if dish_name else None,
        date=when,
        qty=_positive(out.get("qty")),
        unit=unit[:UNIT_MAX] if unit else None,
        price=_positive(out.get("price")),
        kind=kind,
        source="model",
    )
    return _usable(note, today)


def _catalog(conn: sqlite3.Connection) -> tuple[list[str], dict[int, str]]:
    items = [str(r[0]) for r in conn.execute("SELECT item FROM items ORDER BY item").fetchall()]
    dishes = {
        int(i): str(n)
        for i, n in conn.execute(
            "SELECT id, name_en FROM dishes WHERE active = 1 ORDER BY id"
        ).fetchall()
    }
    return items, dishes


def parse(
    conn: sqlite3.Connection,
    llm: Any,
    run_id: int,
    text: str,
    today: date | None = None,
) -> ParsedNote:
    """Prod entry: catalog from the DB, `llm.call` with note_parse; `other` on cap or error."""
    day = _today(today)
    items, dishes = _catalog(conn)

    def call(messages: Any, output_format: Any = None) -> Any:
        return llm.call(
            purpose=PURPOSE,
            run_id=run_id,
            prompt=PROMPT,
            messages=messages,
            output_format=output_format,
        )

    try:
        return parse_note(call, text, day, items=items, dishes=dishes)
    except app_llm.LLMError:  # CapExceeded and SpendLimitReached are LLMErrors too
        return ParsedNote("other", source="fallback")


# --- parse: keyword baseline (16.2) ----------------------------------------------------

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("use_soon", ("use soon", "going bad", "going off", "stale", "use up")),
    ("item_bought", ("bought", "got", "picked up")),
    ("item_out", ("out of", "finished", "ran out", "over", "no more")),
    ("exclude", ("no", "don't make", "dont make", "avoid", "skip")),
    ("event", ("guests", "eating out", "dinner out", "fast")),
)


def _has(words: str, phrase: str) -> bool:
    return re.search(rf"(?<![\w']){re.escape(phrase)}(?![\w'])", words) is not None


def _names(words: str, name: str) -> bool:
    """`name` as whole words, allowing a plural (carrot, carrots, tomatoes)."""
    pattern = rf"(?<![\w']){re.escape(name)}(?:e?s)?(?![\w'])"
    return re.search(pattern, words) is not None


def _longest(words: str, names: Sequence[str]) -> str | None:
    hits = [n for n in names if n.strip() and _names(words, n.strip().lower())]
    return max(hits, key=lambda n: len(n.strip())) if hits else None


def _keyword_date(words: str, today: date) -> date | None:
    if _has(words, "today"):
        return today
    if _has(words, "tomorrow"):
        return today + timedelta(days=1)
    for index, name in enumerate(_WEEKDAYS):
        if _has(words, name):
            return today + timedelta(days=(index - today.weekday()) % 7)
    return None


def keyword_parse(
    text: str,
    today: date,
    *,
    items: Sequence[str],
    dishes: Mapping[int, str],
) -> ParsedNote:
    """The keyword-rules baseline: no model. Unresolved -> other."""
    words = " ".join(text.lower().split())
    other = ParsedNote("other", source="keyword")
    rule = next((name for name, phrases in _RULES if any(_has(words, p) for p in phrases)), None)
    if rule is None:
        return other
    when = _keyword_date(words, today)
    item = _longest(words, items)
    if rule == "exclude":
        dish = _longest(words, list(dishes.values()))
        if dish is not None:
            dish_id = next(i for i, n in dishes.items() if n == dish)
            return ParsedNote("exclude_dish", dish_id=dish_id, date=when, source="keyword")
        if item is None:
            return other
        return ParsedNote("exclude_item", item=item, date=when, source="keyword")
    if rule == "event":
        if when is None:
            return other
        return ParsedNote("event", date=when, source="keyword")
    if item is None:
        return other
    if rule == "item_bought":
        price = re.search(r"(?:₹|rs\.?)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:rs|rupees)\b", words)
        if price is None:
            return other
        rest = words[: price.start()] + " " + words[price.end() :]
        qty = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(kg|g|l|ml|pcs?|dozen)?\b", rest)
        if qty is None:
            return other
        return ParsedNote(
            "item_bought",
            item=item,
            qty=float(qty.group(1)),
            unit=qty.group(2),
            price=float(price.group(1) or price.group(2)),
            source="keyword",
        )
    return ParsedNote(rule, item=item, date=when, source="keyword")
