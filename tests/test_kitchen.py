"""Unit tests for app/kitchen.py (K2, tech-design 8.2): window, media paths."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app import kitchen


def test_window_is_yesterday_to_seven_days_ahead() -> None:
    days = kitchen.window(date(2026, 12, 31))
    assert days[0] == date(2026, 12, 30) and days[-1] == date(2027, 1, 7) and len(days) == 9


def test_media_dir_defaults_next_to_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(kitchen.MEDIA_ENV, raising=False)
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "ladle.db"))
    assert kitchen.media_dir() == tmp_path / "media"
    monkeypatch.setenv(kitchen.MEDIA_ENV, str(tmp_path / "elsewhere"))
    assert kitchen.media_dir() == tmp_path / "elsewhere"


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "media"
    (root / "photos" / "sub").mkdir(parents=True)
    (root / "audio").mkdir()
    (root / "photos" / "a.JPG").write_bytes(b"x")
    (root / "photos" / "sub" / "b.webp").write_bytes(b"x")
    (root / "photos" / "dir.png").mkdir()
    (root / "photos" / "fake.png").symlink_to(root / "photos" / "notes.txt")
    (root / "photos" / "notes.txt").write_text("x")
    (root / "photos" / "loop.png").symlink_to(root / "photos" / "loop.png")
    (root / "audio" / "c.mp3").write_bytes(b"x")
    (root / "secret.png").write_bytes(b"x")
    monkeypatch.setenv(kitchen.MEDIA_ENV, str(root))
    return root


@pytest.mark.parametrize(
    ("kind", "stored", "ok"),
    [
        ("photo", "a.JPG", True),  # extension case doesn't matter
        ("photo", "sub/b.webp", True),
        ("photo", "sub/../a.JPG", True),  # stays inside the folder
        ("photo", "../secret.png", False),
        ("photo", "dir.png", False),  # a folder
        ("photo", "fake.png", False),  # a link to another kind of file
        ("photo", "loop.png", False),  # a link loop
        ("photo", "notes.txt", False),
        ("photo", "", False),
        ("photo", None, False),
        ("photo", "c.mp3", False),  # audio is not a photo
        ("audio", "c.mp3", True),
        ("audio", "../photos/a.JPG", False),
    ],
)
def test_resolve_keeps_media_inside_its_folder(
    media: Path, kind: kitchen.Kind, stored: str | None, ok: bool
) -> None:
    assert (kitchen.resolve(kind, stored) is not None) == ok


def test_resolve_refuses_absolute_paths(media: Path) -> None:
    assert kitchen.resolve("photo", str(media / "photos" / "a.JPG")) is None


def test_week_skips_rows_with_a_badly_written_date(tmp_path: Path) -> None:
    import sqlite3

    from app import db

    path = tmp_path / "ladle.db"
    db.migrate(path)
    conn = db.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO dishes (id, name_en, name_ta, slots, main_items) "
        "VALUES (1, 'a', 'b', '[\"lunch\"]', '[\"x\"]')"
    )
    conn.execute("INSERT INTO plans (version, created_at, job) VALUES (1, 't', 'j')")
    for day in ("2026-12-11", "2026-12-1"):  # the second sorts inside the window
        conn.execute(
            "INSERT INTO meals (date, slot, dish_id, plan_version) VALUES (?, 'lunch', 1, 1)",
            (day,),
        )
    body = kitchen.week(conn, date(2026, 12, 10))
    conn.close()
    shown = [d["date"] for d in body["days"] if d["lunch"]]
    assert shown == ["2026-12-11"]
