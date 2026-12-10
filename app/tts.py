"""Audio clips for the kitchen screen (issue K4, tech-design 7.3).

A clip is the dish's Tamil name spoken by a TTS provider, made once per dish and voice and
kept forever (tech-design 10). The kitchen plays each dish's chosen clip (8.3). Clips live
under `<media>/audio/<dish_id>/`, and `audio_clips.path` is relative to `<media>/audio`.

The provider and voice are chosen by the week-1 voice test (tech-design 15, item 1), so only
the offline `silent` provider is registered here. A real provider is a later change that
needs Kirushanth's approval of its host and secret (gates.md). A household recording
(`record_clip`) is the prd 7 fallback.

No function here writes an event: making clips is an operator step, like the seed import,
and prd 8.1 has no event for it.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import sqlite3
import tempfile
import wave
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app import kitchen

VOICE_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
RECORDING_MAX_BYTES = 5 * 1024 * 1024
RECORDING_PROVIDER = "recording"
RECORDING_VOICE = "household"
AUDIO_EXTENSIONS = frozenset(kitchen.MEDIA_TYPES["audio"])


class TTSError(Exception):
    """A provider could not make a clip (its own failure, never the text it was given)."""


class TTSProvider(Protocol):
    """What `make_clips` needs from a TTS provider."""

    @property
    def name(self) -> str: ...  # stored as audio_clips.provider

    @property
    def extension(self) -> str: ...  # one of AUDIO_EXTENSIONS, with the dot

    def synthesize(self, text: str, voice: str) -> bytes: ...


class SilentProvider:
    """Offline provider for local runs and dry runs: one second of silence, whatever the text."""

    name = "silent"
    extension = ".wav"
    rate = 8000

    def synthesize(self, text: str, voice: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(self.rate)
            out.writeframes(b"\x00\x00" * self.rate)
        return buf.getvalue()


# Name -> no-argument factory. A real provider (Sarvam or Google) is added after the voice
# test, with its host and secret approved (tech-design 7.3, 10, 13).
PROVIDERS: dict[str, Callable[[], TTSProvider]] = {"silent": SilentProvider}


@dataclass(frozen=True)
class MakeResult:
    """Counts only, so nothing printed from it can hold a dish name."""

    made: int = 0
    kept: int = 0
    failed: int = 0
    skipped: int = 0
    chars: int = 0


def check_voice(voice: str) -> str:
    """A voice becomes part of a file name, so it is held to a safe shape."""
    if not isinstance(voice, str) or not VOICE_RE.fullmatch(voice):
        raise ValueError("a voice must be 1 to 40 letters, digits, '_' or '-'")
    return voice


def _check_provider(provider: TTSProvider) -> None:
    check_voice(provider.name)  # the provider name is part of the file name too
    if provider.name == RECORDING_PROVIDER:  # reserved for household recordings
        raise ValueError(f"provider name {RECORDING_PROVIDER!r} is reserved")
    if provider.extension not in AUDIO_EXTENSIONS:
        raise ValueError(f"provider extension must be one of {sorted(AUDIO_EXTENSIONS)}")


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One committed unit of work, whatever the connection's isolation level."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _write_atomic(target: Path, data: bytes) -> None:
    """Write to a temp file in the same folder, then rename, so no half file is ever served."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _dishes(conn: sqlite3.Connection, dish_ids: Sequence[int] | None) -> list[tuple[int, str]]:
    if dish_ids is None:
        rows = conn.execute(
            "SELECT id, name_ta FROM dishes WHERE active = 1 ORDER BY id"
        ).fetchall()
        return [(int(r[0]), str(r[1])) for r in rows]
    wanted = sorted({int(d) for d in dish_ids})
    found: dict[int, str] = {}
    for dish_id in wanted:
        row = conn.execute("SELECT id, name_ta FROM dishes WHERE id = ?", (dish_id,)).fetchone()
        if row is None:
            raise ValueError(f"no dish with id {dish_id}")
        found[int(row[0])] = str(row[1])
    return sorted(found.items())


def _has_playable_chosen(conn: sqlite3.Connection, media_dir: Path, dish_id: int) -> bool:
    """A chosen clip whose file is gone plays nothing, so it does not count as chosen."""
    rows = conn.execute(
        "SELECT path FROM audio_clips WHERE dish_id = ? AND chosen = 1", (dish_id,)
    ).fetchall()
    return any(kitchen.resolve_in(media_dir, "audio", r[0]) is not None for r in rows)


def make_clips(
    conn: sqlite3.Connection,
    media_dir: Path,
    provider: TTSProvider,
    voices: Sequence[str],
    *,
    dish_ids: Sequence[int] | None = None,
    max_new: int = 50,
) -> MakeResult:
    """Make the missing clips for each dish and voice; keep the ones already there.

    Raises ValueError before any call for a bad voice, a bad provider shape, no voices or
    an unknown dish id. A TTSError, an empty answer or a failed write counts as failed and
    the run goes on; after `max_new` provider calls the rest are skipped. Each clip commits
    on its own, so a failure keeps the clips already made.
    """
    if not voices:
        raise ValueError("at least one voice is needed")
    for voice in voices:
        check_voice(voice)
    _check_provider(provider)
    if max_new < 0:
        raise ValueError("max_new must be 0 or more")
    dishes = _dishes(conn, dish_ids)

    made = kept = failed = skipped = chars = calls = 0
    audio_root = media_dir / kitchen.FOLDERS["audio"]
    for dish_id, name_ta in dishes:
        for voice in dict.fromkeys(voices):  # a repeated voice is one clip
            row = conn.execute(
                "SELECT id, path FROM audio_clips WHERE dish_id = ? AND provider = ? AND voice = ?"
                " ORDER BY id LIMIT 1",
                (dish_id, provider.name, voice),
            ).fetchone()
            if row is not None and kitchen.resolve_in(media_dir, "audio", row[1]) is not None:
                kept += 1
                continue
            if calls >= max_new:
                skipped += 1
                continue
            calls += 1
            chars += len(name_ta)
            try:
                data = provider.synthesize(name_ta, voice)
            except TTSError:
                failed += 1
                continue
            if not isinstance(data, bytes) or not data:
                failed += 1
                continue
            relative = f"{dish_id}/{provider.name}-{voice}{provider.extension}"
            try:
                _write_atomic(audio_root / relative, data)
                with _transaction(conn):
                    if row is not None:
                        conn.execute(
                            "UPDATE audio_clips SET path = ? WHERE id = ?", (relative, row[0])
                        )
                    else:
                        chosen = 0 if _has_playable_chosen(conn, media_dir, dish_id) else 1
                        if chosen:
                            conn.execute(
                                "UPDATE audio_clips SET chosen = 0 WHERE dish_id = ?", (dish_id,)
                            )
                        conn.execute(
                            "INSERT INTO audio_clips (dish_id, provider, voice, path, chosen)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (dish_id, provider.name, voice, relative, chosen),
                        )
            except (OSError, sqlite3.Error):
                failed += 1
                continue
            made += 1
    return MakeResult(made, kept, failed, skipped, chars)


def record_clip(conn: sqlite3.Connection, media_dir: Path, dish_id: int, source: Path) -> int:
    """Store a household recording as the dish's chosen clip; return its clip id."""
    if conn.execute("SELECT 1 FROM dishes WHERE id = ?", (dish_id,)).fetchone() is None:
        raise ValueError(f"no dish with id {dish_id}")
    ext = source.suffix.lower()
    if ext not in AUDIO_EXTENSIONS:
        raise ValueError(f"a recording must be one of {sorted(AUDIO_EXTENSIONS)}")
    if not source.is_file():
        raise ValueError("the recording is not a file")
    size = source.stat().st_size
    if size == 0 or size > RECORDING_MAX_BYTES:
        raise ValueError("a recording must be between 1 byte and 5 MB")

    folder = media_dir / kitchen.FOLDERS["audio"] / str(dish_id)
    n = 1
    while (folder / f"{RECORDING_PROVIDER}-{n}{ext}").exists():
        n += 1
    relative = f"{dish_id}/{RECORDING_PROVIDER}-{n}{ext}"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".part")
    os.close(fd)
    try:
        shutil.copyfile(source, tmp)
        os.replace(tmp, folder / f"{RECORDING_PROVIDER}-{n}{ext}")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    with _transaction(conn):
        conn.execute("UPDATE audio_clips SET chosen = 0 WHERE dish_id = ?", (dish_id,))
        cur = conn.execute(
            "INSERT INTO audio_clips (dish_id, provider, voice, path, chosen)"
            " VALUES (?, ?, ?, ?, 1)",
            (dish_id, RECORDING_PROVIDER, RECORDING_VOICE, relative),
        )
        clip_id = cur.lastrowid
    if clip_id is None:  # never for a plain INSERT; keeps the type exact
        raise sqlite3.DatabaseError("insert returned no row id")
    return int(clip_id)


def choose_clip(conn: sqlite3.Connection, clip_id: int) -> None:
    """Make this clip its dish's only chosen clip."""
    row = conn.execute("SELECT dish_id FROM audio_clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None:
        raise ValueError(f"no clip with id {clip_id}")
    with _transaction(conn):
        conn.execute(
            "UPDATE audio_clips SET chosen = CASE WHEN id = ? THEN 1 ELSE 0 END WHERE dish_id = ?",
            (clip_id, row[0]),
        )
