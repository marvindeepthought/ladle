"""Builder's unit tests for app.tts (K4, tech-design 7.4), beyond the acceptance tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app import db, tts


class Fake:
    name = "fake"
    extension = ".mp3"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def synthesize(self, text: str, voice: str) -> bytes:
        self.calls.append((text, voice))
        return b"ID3-synthetic"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = db.connect(path)  # isolation_level None, as the app and the script use it
    for n in range(2):
        c.execute(
            "INSERT INTO dishes (name_en, name_ta, slots, main_items) VALUES (?, ?, ?, ?)",
            (f"Dish {n}", f"உணவு {n}", json.dumps(["lunch"]), json.dumps([f"item{n}"])),
        )
    return c


def _clips(conn: sqlite3.Connection) -> list[tuple[int, int, str, str, str, int]]:
    rows = conn.execute(
        "SELECT id, dish_id, provider, voice, path, chosen FROM audio_clips ORDER BY id"
    ).fetchall()
    return [tuple(r) for r in rows]  # type: ignore[misc]


def test_autocommit_connection_commits_each_clip(conn: sqlite3.Connection, tmp_path: Path) -> None:
    result = tts.make_clips(conn, tmp_path / "media", Fake(), ["v1"])
    assert (result.made, result.failed) == (2, 0)
    assert not conn.in_transaction
    other = sqlite3.connect(tmp_path / "ladle.db")
    assert other.execute("SELECT count(*) FROM audio_clips").fetchone()[0] == 2


def test_repeated_voice_is_one_clip(conn: sqlite3.Connection, tmp_path: Path) -> None:
    fake = Fake()
    result = tts.make_clips(conn, tmp_path / "media", fake, ["v1", "v1"])
    assert result.made == 2 and len(fake.calls) == 2


def test_no_voices_or_bad_provider_shape_is_refused(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        tts.make_clips(conn, tmp_path, Fake(), [])
    bad_ext = Fake()
    bad_ext.extension = ".exe"
    with pytest.raises(ValueError):
        tts.make_clips(conn, tmp_path, bad_ext, ["v1"])
    bad_name = Fake()
    bad_name.name = "../up"
    with pytest.raises(ValueError):
        tts.make_clips(conn, tmp_path, bad_name, ["v1"])
    assert bad_ext.calls == [] and bad_name.calls == [] and _clips(conn) == []


def test_failed_write_counts_as_failed_and_writes_no_row(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    media = tmp_path / "media"
    (media / "audio").mkdir(parents=True)
    (media / "audio" / "1").write_text("a file where the dish folder should be")
    result = tts.make_clips(conn, media, Fake(), ["v1"])
    assert (result.made, result.failed) == (1, 1)
    assert [r[1] for r in _clips(conn)] == [2]


def test_inactive_dish_is_made_only_when_named(conn: sqlite3.Connection, tmp_path: Path) -> None:
    conn.execute("UPDATE dishes SET active = 0 WHERE id = 2")
    assert tts.make_clips(conn, tmp_path, Fake(), ["v1"]).made == 1
    assert tts.make_clips(conn, tmp_path, Fake(), ["v1"], dish_ids=[2]).made == 1


def test_choose_unknown_clip_and_record_limits(conn: sqlite3.Connection, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        tts.choose_clip(conn, 99)
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        tts.record_clip(conn, tmp_path, 1, empty)
    big = tmp_path / "big.mp3"
    big.write_bytes(b"\0" * (tts.RECORDING_MAX_BYTES + 1))
    with pytest.raises(ValueError):
        tts.record_clip(conn, tmp_path, 1, big)
    ok = tmp_path / "ok.mp3"
    ok.write_bytes(b"ID3")
    with pytest.raises(ValueError):
        tts.record_clip(conn, tmp_path, 99, ok)
    assert _clips(conn) == []
    first = tts.record_clip(conn, tmp_path, 1, ok)
    second = tts.record_clip(conn, tmp_path, 1, ok)
    paths = {r[0]: r[4] for r in _clips(conn)}
    assert paths == {first: "1/recording-1.mp3", second: "1/recording-2.mp3"}
    assert [r[0] for r in _clips(conn) if r[5]] == [second]


def test_kitchen_serves_the_made_clip(conn: sqlite3.Connection, tmp_path: Path) -> None:
    from app import kitchen

    media = tmp_path / "media"
    tts.make_clips(conn, media, Fake(), ["v1"])
    path = conn.execute("SELECT path FROM audio_clips WHERE dish_id = 1").fetchone()[0]
    found = kitchen.resolve_in(media, "audio", path)
    assert found is not None and found.read_bytes() == b"ID3-synthetic"


def test_new_clip_is_chosen_when_the_chosen_file_is_gone(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    media = tmp_path / "media"
    tts.make_clips(conn, media, Fake(), ["v1"], dish_ids=[1])
    (media / "audio" / "1" / "fake-v1.mp3").unlink()
    tts.make_clips(conn, media, Fake(), ["v2"], dish_ids=[1])
    chosen = [(r[3], r[5]) for r in _clips(conn)]
    assert chosen == [("v1", 0), ("v2", 1)]


def test_recording_provider_name_is_reserved(conn: sqlite3.Connection, tmp_path: Path) -> None:
    fake = Fake()
    fake.name = "recording"
    with pytest.raises(ValueError):
        tts.make_clips(conn, tmp_path, fake, ["household"])
    assert fake.calls == []
