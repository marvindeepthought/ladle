"""add_note and cancel_note through the bot (issue B9; contract in tech-design 8.9).

Both are `ProposalSpec`s of kind `none` (no touched row, no version check, prd 5.7 rule 2) on
B3's framework, listed in `proposals.default_specs()`. add_note types the note from B2's
validated `choose_action` fields (no second model call); the item is model output, so it is
mapped to a catalog item before anything else and never shown as the model wrote it (6.4,
16.5). Every write goes through `app.notes` (`add_note`, `cancel_note`), which records the
events. Texts are written by code from the checked note, catalog names and the household's own
words (quoted, cleaned and cut), never model text.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from typing import Any

from app import clock, notes
from app.bot.bills import money, resolve_item
from app.bot.proposals import Fields, ProposalSpec, long_day

WORDS_MAX = 120  # characters of the household's words quoted in a proposal (8.9)
UNKNOWN_ITEM = (
    "I don't know that item, so I didn't add the note. "
    "Please use the name as it is on the shopping list."
)
NOT_OPEN = "That note is no longer open."
BOUGHT = (
    "A bought note can't be cancelled, because it is already in spend. Fix its bill line instead."
)

_ITEM_TYPES = frozenset({"exclude_item", "item_out", "item_bought", "use_soon"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _today() -> date:
    return clock.now_ist().date()


def words(text: str | None) -> str:
    """The household's words for a proposal: control characters removed, whitespace collapsed,
    cut to `WORDS_MAX` characters with `…`."""
    cleaned = " ".join(_CONTROL.sub(" ", text or "").split())
    if len(cleaned) > WORDS_MAX:
        cleaned = cleaned[:WORDS_MAX].rstrip() + "…"
    return cleaned


def _message_text(conn: sqlite3.Connection, f: Fields) -> str | None:
    message_id = f.get("message_id")
    if not isinstance(message_id, int):
        return None
    row = conn.execute("SELECT text FROM bot_messages WHERE id = ?", (message_id,)).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _number(value: float) -> str:
    return f"{value:g}"


# ----------------------------------------------------------------------------- add_note


def _parsed(conn: sqlite3.Connection, f: Fields) -> notes.ParsedNote | str:
    """The note B2's fields describe, as `check_note` stores it, or a refusal."""
    kind = str(f["note_type"])
    item: str | None = None
    if kind in _ITEM_TYPES:
        item = resolve_item(conn, str(f.get("item") or ""))
        if item is None:
            return UNKNOWN_ITEM
    day = f.get("date")
    if isinstance(day, str):
        day = date.fromisoformat(day)
    parsed = notes.ParsedNote(
        type=kind,
        item=item,
        dish_id=f.get("dish"),
        date=day,
        qty=f.get("qty"),
        price=f.get("price"),
        source="given",
    )
    try:
        return notes.check_note(conn, parsed, _today())
    except notes.NoteRefused as refused:
        return refused.reason


def _check_add(conn: sqlite3.Connection, f: Fields) -> str | None:
    parsed = _parsed(conn, f)
    return parsed if isinstance(parsed, str) else None


def _end(note: notes.ParsedNote) -> str:
    last = note.date if note.date is not None else _today() + timedelta(days=notes.NOTE_DAYS - 1)
    return long_day(last)


def _dish_name(conn: sqlite3.Connection, dish_id: int | None) -> str:
    row = conn.execute("SELECT name_en FROM dishes WHERE id = ?", (dish_id,)).fetchone()
    return str(row[0]) if row else "that dish"


def _texts(conn: sqlite3.Connection, note: notes.ParsedNote, said: str) -> tuple[str, str]:
    item = note.item or ""
    if note.type == "exclude_item":
        end = _end(note)
        return (
            f"Add a note: no {item} in meals until {end}?",
            f"Noted: no {item} in meals until {end}.",
        )
    if note.type == "exclude_dish":
        end, dish = _end(note), _dish_name(conn, note.dish_id)
        return f"Add a note: don't plan {dish} until {end}?", f"Noted: no {dish} until {end}."
    if note.type == "item_out":
        return (
            f"Add a note: out of {item}? It goes on the shopping list until {_end(note)} or "
            "until it's bought.",
            f"Noted: out of {item}.",
        )
    if note.type == "item_bought":
        bought = (
            f"bought {_number(float(note.qty or 0))} {item} for {money(float(note.price or 0))}"
        )
        return (
            f"Add a note: {bought}? It goes into spend and the pantry.",
            f"Noted: {bought}.",
        )
    if note.type == "use_soon":
        return (
            f"Add a note: use {item} soon?",
            f"Noted: {item} will be used in the next meals that can take it.",
        )
    quoted = f'\n"{said}"' if said else ""
    if note.type == "event" and note.date is not None:
        day = long_day(note.date)
        return f"Add a note for {day}?{quoted}", f"Noted for {day}.{quoted}"
    return f"Add this note for the planner?{quoted}", f"Noted.{quoted}"


def _render_add(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    parsed = _parsed(conn, f)
    if isinstance(parsed, str):  # refused since it was proposed; recheck says why at Confirm
        return "Add that note?", "Noted."
    return _texts(conn, parsed, words(_message_text(conn, f)))


def _apply_add(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    parsed = _parsed(conn, f)
    if isinstance(parsed, str):
        return  # recheck refused it first; kept for safety
    text = _message_text(conn, f)
    if not text:
        text = _texts(conn, parsed, "")[0]
    notes.add_note(conn, parsed, text=text, role=role, today=_today())


# ----------------------------------------------------------------------------- cancel_note


def _note_row(conn: sqlite3.Connection, f: Fields) -> tuple[str, str, Any] | None:
    """(type, text, payload) of the note to cancel when it is open today, else None."""
    note_id = int(f["note_id"])
    for note in notes.open_notes(conn, _today()):
        if note.id == note_id:
            return note.type, note.text, note.payload
    return None


def _check_cancel(conn: sqlite3.Connection, f: Fields) -> str | None:
    row = _note_row(conn, f)
    if row is None:
        return NOT_OPEN
    if row[0] == "item_bought":
        return BOUGHT
    return None


def _render_cancel(conn: sqlite3.Connection, f: Fields) -> tuple[str, str]:
    found = conn.execute("SELECT text FROM notes WHERE id = ?", (int(f["note_id"]),)).fetchone()
    said = words(str(found[0]) if found else "")
    return f'Cancel the note "{said}"?', f'Cancelled the note "{said}".'


def _apply_cancel(conn: sqlite3.Connection, f: Fields, role: str) -> None:
    notes.cancel_note(conn, int(f["note_id"]), role=role, today=_today())


SPECS: tuple[ProposalSpec, ...] = (
    ProposalSpec(
        "add_note", "none", _check_add, _render_add, _apply_add, recheck=_check_add,
        with_message=True,
    ),
    ProposalSpec(
        "cancel_note", "none", _check_cancel, _render_cancel, _apply_cancel,
        recheck=_check_cancel,
    ),
)  # fmt: skip

__all__ = ["SPECS", "words", "UNKNOWN_ITEM", "NOT_OPEN", "BOUGHT"]
