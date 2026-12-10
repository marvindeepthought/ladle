"""Week-1 told-the-cook backfill (issue V1, prd 8.4, tech-design 5.1).

Week 1 (7 to 12 Dec 2026) runs by hand: the second household member keeps the answers in a
note, and this stores them as `told_cook_answered` events with `via` `backfill` and
device_role `system`, so the followed-day view (`v_followed_days`) counts them.

The answers file lives in private project files, never in the repo:

    {"told_cook": [{"date": "YYYY-MM-DD", "answer": "yes" | "no"}, ...]}

Each date is a cook day (Monday to Saturday), not after today in IST, and appears once; no
other fields. Problem lines name the entry number and the field, never a value.
`scripts/backfill_told_cook.py` is the command line.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date
from importlib import metadata
from pathlib import Path
from typing import Any

from app import clock, db, events

KEY = "told_cook"
ANSWERS = ("yes", "no")


@dataclass
class Parsed:
    """The answers in a file once checked; `errors` empty means it can be stored."""

    answers: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Result:
    written: int
    unchanged: int


def _app_version() -> str:
    try:
        return metadata.version("ladle")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def check_file(path: Path) -> Parsed:
    """Validate the answers file; touches no database."""
    out = Parsed()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        out.errors.append("file: not a readable UTF-8 JSON file")
        return out
    if not isinstance(raw, dict) or set(raw) != {KEY} or not isinstance(raw[KEY], list):
        out.errors.append(f'file: must be an object with only the key "{KEY}" holding a list')
        return out

    today = clock.now_ist().date()
    seen: set[str] = set()
    for n, entry in enumerate(raw[KEY], start=1):
        where = f"entry {n}"
        if not isinstance(entry, dict):
            out.errors.append(f"{where}: not an object")
            continue
        problems = [
            f"{where}: {key}: unknown field" for key in entry if key not in ("date", "answer")
        ]
        day = _parse_date(entry.get("date"))
        if "date" not in entry:
            problems.append(f"{where}: date: missing")
        elif day is None:
            problems.append(f"{where}: date: not a YYYY-MM-DD date")
        elif day.weekday() == 6:
            problems.append(f"{where}: date: a Sunday is not a cook day")
        elif day > today:
            problems.append(f"{where}: date: after today (IST)")
        elif day.isoformat() in seen:
            problems.append(f"{where}: date: repeats an earlier entry")
        answer = entry.get("answer")
        if "answer" not in entry:
            problems.append(f"{where}: answer: missing")
        elif answer not in ANSWERS:
            problems.append(f"{where}: answer: must be yes or no")
        if day is not None:
            seen.add(day.isoformat())
        if problems or day is None or not isinstance(answer, str):
            out.errors.extend(problems)
        else:
            out.answers.append((day.isoformat(), answer))
    return out


def write(conn: sqlite3.Connection, answers: list[tuple[str, str]]) -> Result:
    """Store the answers in one transaction; dates already holding the answer are left alone."""
    written = unchanged = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for day, answer in answers:
            row = conn.execute(
                "SELECT told_cook FROM days WHERE household_id = 1 AND date = ?", (day,)
            ).fetchone()
            previous = row[0] if row else None
            if previous == answer:
                unchanged += 1
                continue
            conn.execute(
                "INSERT INTO days (household_id, date, told_cook) VALUES (1, ?, ?) "
                "ON CONFLICT (household_id, date) DO UPDATE SET told_cook = excluded.told_cook",
                (day, answer),
            )
            events.record(
                conn,
                {
                    "event_id": str(uuid.uuid4()),
                    "type": "told_cook_answered",
                    "device_role": "system",
                    "app_version": _app_version(),
                    "device_ts": clock.now().isoformat(timespec="milliseconds"),
                    "payload": {
                        "date": day,
                        "answer": answer,
                        "previous_answer": previous,
                        "via": "backfill",
                    },
                },
            )
            written += 1
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return Result(written=written, unchanged=unchanged)


def backfill(db_path: Path, path: Path) -> tuple[Parsed, Result | None]:
    """Check the file; only if it passes, migrate the database and store the answers."""
    parsed = check_file(path)
    if parsed.errors:
        return parsed, None
    db.migrate(db_path)
    conn = db.connect(db_path)
    try:
        return parsed, write(conn, parsed.answers)
    finally:
        conn.close()
