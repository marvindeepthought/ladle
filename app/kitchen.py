"""Kitchen screen data (issue K2, tech-design 8.3): the week window, photos and audio.

The kitchen reads this week's plan and media and nothing else (prd 6). `week()` answers
`GET /kitchen/week.json`; `media_file()` finds the file behind `/kitchen/photo/<id>` and
`/kitchen/audio/<id>`. Which slot to show is decided on the device, never here, so a screen
keeps working offline and across midnight.

Media live under one folder, env `LADLE_MEDIA_DIR` (default: `media` next to the database).
`dishes.photo_path` is relative to `<media>/photos` and `audio_clips.path` to
`<media>/audio`. A stored path is resolved inside its folder and anything else counts as
missing: absolute paths, `..`, links that leave the folder, non-files, other extensions.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from app import clock, db

MEDIA_ENV = "LADLE_MEDIA_DIR"

# Days around today in week.json: yesterday (a device a little behind) to 7 days ahead
# (a screen that loses the network still has tomorrow and the rest of the week).
DAYS_BEFORE = 1
DAYS_AFTER = 7

SLOTS = ("lunch", "dinner")

Kind = Literal["photo", "audio"]

# Extension -> media type. Anything else counts as missing (tech-design 8.3).
MEDIA_TYPES: dict[Kind, dict[str, str]] = {
    "photo": {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    },
    "audio": {".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".wav": "audio/wav"},
}
FOLDERS: dict[Kind, str] = {"photo": "photos", "audio": "audio"}


def media_dir() -> Path:
    """The media folder: LADLE_MEDIA_DIR, else `media` next to the database."""
    configured = os.environ.get(MEDIA_ENV, "")
    if configured:
        return Path(configured)
    return db.db_path_from_env().parent / "media"


def window(today: date) -> list[date]:
    """The dates week.json covers, oldest first."""
    return [today + timedelta(days=n) for n in range(-DAYS_BEFORE, DAYS_AFTER + 1)]


def resolve(kind: Kind, stored: str | None) -> Path | None:
    """The file a stored photo or clip path names, or None when it counts as missing."""
    if not stored:  # no media folder needed (nor LADLE_DB_PATH) for a dish without media
        return None
    return resolve_in(media_dir(), kind, stored)


def resolve_in(media: Path, kind: Kind, stored: str | None) -> Path | None:
    """`resolve` against a given media folder (K4's clip maker is handed its folder)."""
    if not stored:
        return None
    relative = Path(stored)
    if relative.is_absolute() or relative.suffix.lower() not in MEDIA_TYPES[kind]:
        return None
    folder = (media / FOLDERS[kind]).resolve()
    try:
        target = (folder / relative).resolve(strict=True)
    except (OSError, RuntimeError):  # missing, or a link loop
        return None
    if not target.is_relative_to(folder) or not target.is_file():
        return None
    if target.suffix.lower() not in MEDIA_TYPES[kind]:  # a link to another kind of file
        return None
    return target


def media_type(path: Path, kind: Kind) -> str:
    return MEDIA_TYPES[kind][path.suffix.lower()]


def _shown_meals(conn: sqlite3.Connection, today: date) -> list[sqlite3.Row]:
    dates = window(today)
    rows: list[sqlite3.Row] = conn.execute(
        "SELECT m.date, m.slot, m.position, m.dish_id, m.plan_version, d.name_ta, d.photo_path"
        " FROM meals m JOIN dishes d ON d.id = m.dish_id"
        " WHERE m.household_id = 1 AND m.date BETWEEN ? AND ?"
        " AND m.status NOT IN ('skipped', 'replaced')"
        " ORDER BY m.date, m.slot, m.position",
        (dates[0].isoformat(), dates[-1].isoformat()),
    ).fetchall()
    return rows


def _chosen_clip(conn: sqlite3.Connection, dish_id: int) -> str | None:
    row = conn.execute(
        "SELECT path FROM audio_clips WHERE dish_id = ? AND chosen = 1 ORDER BY id LIMIT 1",
        (dish_id,),
    ).fetchone()
    return None if row is None else str(row[0])


def week(conn: sqlite3.Connection, today: date | None = None) -> dict[str, Any]:
    """`{version, days}` for week.json (tech-design 8, 8.3)."""
    if today is None:
        today = clock.now_ist().date()
    days: dict[str, dict[str, Any]] = {
        d.isoformat(): {"date": d.isoformat(), "lunch": [], "dinner": []} for d in window(today)
    }
    version = 0
    media: dict[int, tuple[str | None, str | None]] = {}
    for row in _shown_meals(conn, today):
        if row["date"] not in days:  # a date not written as YYYY-MM-DD; never shown
            continue
        dish_id = int(row["dish_id"])
        if dish_id not in media:
            photo = resolve("photo", row["photo_path"])
            audio = resolve("audio", _chosen_clip(conn, dish_id))
            media[dish_id] = (
                f"/kitchen/photo/{dish_id}" if photo else None,
                f"/kitchen/audio/{dish_id}" if audio else None,
            )
        photo_url, audio_url = media[dish_id]
        days[row["date"]][row["slot"]].append(
            {"dish_id": dish_id, "name_ta": row["name_ta"], "photo": photo_url, "audio": audio_url}
        )
        version = max(version, int(row["plan_version"]))
    return {"version": version, "days": list(days.values())}


def media_file(conn: sqlite3.Connection, dish_id: int, kind: Kind) -> Path | None:
    """The photo or chosen clip of a dish shown this week, or None (the route answers 404)."""
    today = clock.now_ist().date()
    if not any(int(r["dish_id"]) == dish_id for r in _shown_meals(conn, today)):
        return None
    if kind == "photo":
        row = conn.execute("SELECT photo_path FROM dishes WHERE id = ?", (dish_id,)).fetchone()
        return None if row is None else resolve("photo", row[0])
    return resolve("audio", _chosen_clip(conn, dish_id))
