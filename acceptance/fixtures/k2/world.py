"""Synthetic kitchen week for the K2 acceptance tests (tech-design 8.3).

Shared by `acceptance/test_k2_kitchen_week.py` (in-process) and `acceptance/e2e/` (a real
browser against the app as a subprocess). Loaded by file path, not imported as a package.

Every dish, name, photo and clip here is made up. Photos are 2x2 PNGs and clips are short
silent WAVs written at runtime, so no media file is committed. Dates are picked inside the
real kitchen window (yesterday to 7 days ahead, IST), because the server clock can't be faked
from outside its process (tech-design 8.3, E2E harness); days 1 to 6 ahead are used for the
dates the tests look at, so a run that crosses IST midnight still lands inside the window.

Layout (tech-design 8.3: `dishes.photo_path` relative to `<media>/photos`, `audio_clips.path`
relative to `<media>/audio`):

    cook_day   lunch: Quillberry Kootu (main), Driftseed Poriyal (side)       plan v4
               dinner: Moonbean Rasam (main); Driftseed Poriyal skipped (pos 1)
    empty_day  no meals at all
    half_day   lunch: Quillberry Kootu, status skipped (so the slot is [])    plan v5
               dinner: Moonbean Rasam
    media_day  lunch: three dishes whose photo is missing in three ways        plan v5
               dinner: three more (no chosen clip, absolute path, wrong ext)
    sunday     lunch and dinner planned (the page must still say no cooking)   plan v5
    yesterday  lunch: Linkvine Adai, photo and clip are symlinks out of the folders
    far_day    10 days ahead, outside the window: Farshore Dosai only          plan v9
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import struct
import wave
import zlib
from dataclasses import dataclass, field
from pathlib import Path

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

SUNDAY_MESSAGE = "இன்று சமையல் இல்லை"
NO_PLAN_MESSAGE = "இன்று திட்டம் இல்லை"
LUNCH_LABEL = "காலை"
DINNER_LABEL = "மாலை"


@dataclass(frozen=True)
class Dish:
    key: str
    name_en: str
    name_ta: str
    photo_ok: bool
    audio_ok: bool
    # Whether the served photo file is a real image (False: bytes that fail to decode).
    photo_decodes: bool = True


@dataclass
class World:
    today: dt.date
    cook_day: dt.date
    empty_day: dt.date
    half_day: dt.date
    media_day: dt.date
    sunday: dt.date
    yesterday: dt.date
    far_day: dt.date
    dishes: dict[str, Dish] = field(default_factory=dict)
    ids: dict[str, int] = field(default_factory=dict)
    photo_bytes: dict[str, bytes] = field(default_factory=dict)
    audio_bytes: dict[str, bytes] = field(default_factory=dict)
    window_version: int = 5

    def dish_id(self, key: str) -> int:
        return self.ids[key]

    def name_ta(self, key: str) -> str:
        return self.dishes[key].name_ta


DISHES = [
    Dish("quillberry", "Quillberry Kootu", "குயில்பழ கூட்டு", True, True),
    Dish("driftseed", "Driftseed Poriyal", "மிதவிதை பொரியல்", True, True),
    Dish("moonbean", "Moonbean Rasam", "நிலவுப்பயறு ரசம்", True, True),
    # media_day lunch: photo missing three ways
    Dish("emberleaf", "Emberleaf Kuzhambu", "தணலிலை குழம்பு", False, True),
    Dish("hollowroot", "Hollowroot Varuval", "குழல்வேர் வறுவல்", False, False),
    Dish("glimmerpod", "Glimmerpod Kootu", "மின்னுகாய் கூட்டு", True, True, photo_decodes=False),
    # media_day dinner
    Dish("saltreed", "Saltreed Sambar", "உப்புநாணல் சாம்பார்", True, False),
    Dish("cinderleaf", "Cinderleaf Thogayal", "சாம்பலிலை துவையல்", False, True),
    Dish("pebblenut", "Pebblenut Pachadi", "கூழாங்கொட்டை பச்சடி", False, False),
    # yesterday: symlinks that leave the media folders
    Dish("linkvine", "Linkvine Adai", "கொடிக்கொடி அடை", False, False),
    # outside the window
    Dish("farshore", "Farshore Dosai", "தொலைக்கரை தோசை", True, True),
]


def png_bytes(rgb: tuple[int, int, int]) -> bytes:
    """A valid 2x2 PNG of one colour."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + bytes(rgb) * 2 for _ in range(2))
    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def wav_bytes(path: Path, frames: int) -> bytes:
    """Write a short silent mono WAV to `path` and return its bytes."""
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(b"\x00\x00" * frames)
    return path.read_bytes()


def pick_dates(today: dt.date) -> dict[str, dt.date]:
    ahead = [today + dt.timedelta(days=n) for n in range(1, 7)]
    cook = [d for d in ahead if d.weekday() != 6]
    sunday = next(
        today + dt.timedelta(days=n)
        for n in range(1, 8)
        if (today + dt.timedelta(days=n)).weekday() == 6
    )
    return {
        "cook_day": cook[0],
        "empty_day": cook[1],
        "half_day": cook[2],
        "media_day": cook[3],
        "sunday": sunday,
        "yesterday": today - dt.timedelta(days=1),
        "far_day": today + dt.timedelta(days=10),
    }


def write_media(media: Path, world: World) -> dict[str, tuple[str | None, list[tuple[str, int]]]]:
    """Create the synthetic media files; return per dish (photo_path, [(clip path, chosen)])."""
    photos = media / "photos"
    audio = media / "audio"
    photos.mkdir(parents=True, exist_ok=True)
    audio.mkdir(parents=True, exist_ok=True)

    colours = {
        "quillberry": (200, 40, 40),
        "driftseed": (40, 160, 40),
        "moonbean": (40, 40, 200),
        "glimmerpod": (0, 0, 0),
        "saltreed": (200, 200, 40),
        "farshore": (40, 200, 200),
    }
    for key, rgb in colours.items():
        data = png_bytes(rgb)
        name = f"{key}.png"
        if key == "glimmerpod":
            data = b"this is not an image at all\n" * 4
            name = "glimmerpod.jpg"
        (photos / name).write_bytes(data)
        world.photo_bytes[key] = data

    # Files outside the photo and audio folders (the media root) and odd files inside.
    outside_png = png_bytes((255, 0, 255))
    (media / "outside.png").write_bytes(outside_png)
    wav_bytes(media / "outside.wav", 400)
    (photos / "pebblenut.gif").write_bytes(png_bytes((10, 10, 10)))
    (audio / "pebblenut.txt").write_text("not a clip\n", encoding="utf-8")
    (photos / "cinderleaf.png").write_bytes(png_bytes((90, 90, 90)))
    (photos / "linkvine.png").symlink_to(media / "outside.png")
    (audio / "linkvine.wav").symlink_to(media / "outside.wav")

    for n, key in enumerate(
        ["quillberry", "driftseed", "moonbean", "emberleaf", "glimmerpod", "cinderleaf", "farshore"]
    ):
        world.audio_bytes[key] = wav_bytes(audio / f"{key}.wav", 800 + 40 * n)
    wav_bytes(audio / "saltreed.wav", 900)  # exists, but its only clip is not chosen

    return {
        "quillberry": ("quillberry.png", [("quillberry.wav", 1)]),
        # The lowest id is a clip that is not chosen and is not on disk; the chosen one is.
        "driftseed": ("driftseed.png", [("driftseed-old.wav", 0), ("driftseed.wav", 1)]),
        "moonbean": ("moonbean.png", [("moonbean.wav", 1)]),
        "emberleaf": ("emberleaf.png", [("emberleaf.wav", 1)]),  # photo file never written
        "hollowroot": ("../outside.png", [("../outside.wav", 1)]),
        "glimmerpod": ("glimmerpod.jpg", [("glimmerpod.wav", 1)]),
        "saltreed": ("saltreed.png", [("saltreed.wav", 0)]),
        "cinderleaf": (str(photos / "cinderleaf.png"), [("cinderleaf.wav", 1)]),
        "pebblenut": ("pebblenut.gif", [("pebblenut.txt", 1)]),
        "linkvine": ("linkvine.png", [("linkvine.wav", 1)]),
        "farshore": ("farshore.png", [("farshore.wav", 1)]),
    }


def seed(db_path: Path, media: Path, today: dt.date | None = None) -> World:
    """Write the synthetic week into an already migrated database and its media folder."""
    if today is None:
        today = dt.datetime.now(IST).date()
    world = World(today=today, **pick_dates(today))
    world.dishes = {d.key: d for d in DISHES}
    media_rows = write_media(media, world)

    conn = sqlite3.connect(db_path)
    try:
        for dish in DISHES:
            photo_path, clips = media_rows[dish.key]
            cur = conn.execute(
                "INSERT INTO dishes (name_en, name_ta, slots, main_items, side,"
                " repeat_gap_days, photo_path, active) VALUES (?, ?, ?, ?, ?, 3, ?, 1)",
                (
                    dish.name_en,
                    dish.name_ta,
                    json.dumps(["lunch", "dinner"]),
                    json.dumps([dish.key]),
                    1 if dish.key == "driftseed" else 0,
                    photo_path,
                ),
            )
            dish_id = cur.lastrowid
            assert dish_id is not None
            world.ids[dish.key] = dish_id
            for path, chosen in clips:
                conn.execute(
                    "INSERT INTO audio_clips (dish_id, provider, voice, path, chosen)"
                    " VALUES (?, 'fake', 'fake', ?, ?)",
                    (dish_id, path, chosen),
                )
        for version in (4, 5, 9):
            conn.execute(
                "INSERT INTO plans (version, created_at, job, inputs) VALUES (?, ?, ?, '{}')",
                (version, f"2026-12-0{version}T15:30:00+00:00", "week_plan"),
            )

        def meal(day: dt.date, slot: str, pos: int, key: str, version: int, status: str) -> None:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, ?, ?, ?, ?, 1, 0, ?, 'synthetic')",
                (day.isoformat(), slot, pos, world.ids[key], version, status),
            )

        w = world
        meal(w.cook_day, "lunch", 0, "quillberry", 4, "planned")
        meal(w.cook_day, "lunch", 1, "driftseed", 4, "changed")
        meal(w.cook_day, "dinner", 0, "moonbean", 4, "planned")
        meal(w.cook_day, "dinner", 1, "driftseed", 4, "skipped")
        meal(w.half_day, "lunch", 0, "quillberry", 5, "skipped")
        meal(w.half_day, "dinner", 0, "moonbean", 5, "planned")
        for pos, key in enumerate(["emberleaf", "hollowroot", "glimmerpod"]):
            meal(w.media_day, "lunch", pos, key, 5, "planned")
        for pos, key in enumerate(["saltreed", "cinderleaf", "pebblenut"]):
            meal(w.media_day, "dinner", pos, key, 5, "planned")
        meal(w.sunday, "lunch", 0, "quillberry", 5, "planned")
        meal(w.sunday, "dinner", 0, "moonbean", 5, "planned")
        meal(w.yesterday, "lunch", 0, "linkvine", 5, "planned")
        meal(w.far_day, "lunch", 0, "farshore", 9, "planned")
        meal(w.far_day, "dinner", 0, "farshore", 9, "planned")
        conn.commit()
    finally:
        conn.close()
    return world


def ist_instant(day: dt.date, hour: int, minute: int, second: int = 0) -> dt.datetime:
    """An aware datetime for a wall-clock time in IST."""
    return dt.datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=IST)
