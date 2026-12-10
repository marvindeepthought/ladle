"""A3 Backups and restore (GitHub issue #23, specs/issues.md A3).

Criterion A4 (prd 12, dry run D6 in prd 13): restore last night's backup into a fresh
volume -> the app starts and shows the same week plan. The issue's eval type is code only.
The criterion is split into parts; each test name carries its part:

    A4.1 archive    a backup is one `ladle-YYYY-MM-DD.tar.gz` (IST date) holding only
                    `ladle.db` (a consistent online copy, never WAL/SHM) and the regular
                    files under `<db dir>/media`.
    A4.2 schedule   idempotent by date; prune keeps 30 dates and never touches other names;
                    a failed put or a failed integrity check leaves no key for today.
    A4.3 restore    restore() rebuilds the database and media byte for byte, newest backup by
                    date or an exact key.
    A4.4 refuse     restore() refuses (RestoreError) and writes nothing for an existing
                    target, a non-empty media directory, an empty store, an unsafe archive,
                    a missing or broken `ladle.db`, a database without `schema_migrations`.
    A4.5 stores     DirStore round trip; store_from_env picks DirStore or names the missing
                    bucket settings, never their values.
    A4.6 job        `backup` is a registered job and runs through jobs.run.
    A4.7 cli        `python -m app.backup backup|restore|list`: key on the last line, exit
                    0/1/2, never database contents or setting values; script wrappers exist.
    A4.8 fresh volume  the dry run itself: with LADLE_RESTORE set and no database file, app
                    startup restores last night's backup and serves, and the week plan is
                    the same; an existing database is never overwritten; a failed restore
                    stops startup without creating an empty database.

Interface contract (tech-design 11.1, commit c7616cf):

    app/backup.py   backup(db_path, store) -> key; restore(store, db_path, key=None) -> key;
                    DirStore(root); BucketStore; store_from_env(); BackupConfigError;
                    RestoreError; main(argv). A store has put(key, path), get(key, dest),
                    keys(), delete(key) (the tests also pass their own in-memory store with
                    those four methods). Registers job `backup` in jobs.JOBS and adds itself to
                    jobs.JOB_MODULES. Key date = clock.now_ist() date.
    Startup         LADLE_RESTORE=latest|<key> with no file at LADLE_DB_PATH: restore from
                    store_from_env(), then migrate and serve; file exists: ignored; restore
                    fails: startup fails, no empty database.
    CLI             python -m app.backup backup | restore --to <db> [--key <k>] | list.

"Shows the same week plan": the kitchen view (`/kitchen/week.json`) needs the kitchen
cookie, which K1 builds, so these tests compare the rows the week view is drawn from
(`meals` joined to `dishes`, and `plans`) and check that the restored app answers /healthz.
The live D6 rehearsal on a new Fly volume is Kirushanth's step and is not run here.

Not tested: BucketStore itself and store_from_env choosing it, because the bucket, its host
and its secrets are still pending Kirushanth's approval (tech-design 11.1, section 15 item
3); a test must not force that dependency in first. The bucket talks to the network, which
these tests never use.

Fixtures (acceptance/fixtures/a3/) are synthetic: invented dishes and items. Everything runs
in-process or as a local subprocess on temp files; no network, model, Telegram or TTS.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import uuid
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "a3"
CATALOG = FIXTURES / "catalog.json"
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"

DB_ENV = "LADLE_DB_PATH"
RESTORE_ENV = "LADLE_RESTORE"
DIR_ENV = "LADLE_BACKUP_DIR"
BUCKET_ENV = ("BUCKET_NAME", "AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")

IST = timezone(timedelta(hours=5, minutes=30))
# 02:00 IST is still the previous day in UTC, so a key built from the UTC date is caught.
NIGHT_1 = datetime(2026, 12, 12, 2, 0, tzinfo=IST)  # UTC 2026-12-11 20:30
NIGHT_2 = datetime(2026, 12, 13, 2, 0, tzinfo=IST)  # UTC 2026-12-12 20:30
KEY_1 = "ladle-2026-12-12.tar.gz"
KEY_2 = "ladle-2026-12-13.tar.gz"
KEY_RE = re.compile(r"^ladle-\d{4}-\d{2}-\d{2}\.tar\.gz$")

# Part of a dish name in the fixture catalog: database contents that output must never show.
PRIVATE_MARKER = "a3-private-marker-lanternmelon"

WEEK = [date(2026, 12, 14) + timedelta(days=i) for i in range(6)]  # Mon 14 to Sat 19 Dec

MEDIA_FILES = {
    "photos/mistbean-sambar.jpg": b"\xff\xd8\xff\xe0 a3 synthetic photo bytes " + bytes(range(64)),
    "audio/clips/mistbean-sambar.ogg": b"OggS a3 synthetic audio " + bytes(range(255, 128, -1)),
    "top-level.txt": b"a3 media file at the top of media/",
}


# --- helpers ---------------------------------------------------------------------------


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"A4: cannot import {name} ({why}, tech-design 11.1): {exc!r}")


def _backup_mod() -> ModuleType:
    return _import("app.backup", "backup, restore and the stores")


def _attr(module: ModuleType, name: str) -> Any:
    value = getattr(module, name, None)
    if value is None:
        pytest.fail(f"A4: app.backup has no `{name}` (tech-design 11.1)")
    return value


def _frozen(at: datetime) -> contextlib.AbstractContextManager[Any]:
    clock = _import("app.clock", "the fake clock, F5")
    return clock.frozen(at)  # type: ignore[no-any-return]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (DB_ENV, RESTORE_ENV, DIR_ENV, *BUCKET_ENV):
        monkeypatch.delenv(name, raising=False)
    _purge_app_modules(monkeypatch)


class MemStore:
    """An in-memory store with the four methods tech-design 11.1 names."""

    def __init__(self, fail_put: bool = False) -> None:
        self.blobs: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.deletes: list[str] = []
        self.fail_put = fail_put

    def put(self, key: str, path: Any) -> None:
        self.puts.append(key)
        if self.fail_put:
            raise OSError("a3 test store: upload failed")
        self.blobs[key] = Path(path).read_bytes()

    def get(self, key: str, dest: Any) -> None:
        Path(dest).write_bytes(self.blobs[key])

    def keys(self) -> list[str]:
        return list(self.blobs)

    def delete(self, key: str) -> None:
        self.deletes.append(key)
        del self.blobs[key]


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> int:
    """Boot F1's app (startup, then shutdown) with the given environment; return /healthz."""
    with monkeypatch.context() as m:
        for name in (RESTORE_ENV, DIR_ENV, *BUCKET_ENV):
            m.delenv(name, raising=False)
        m.setenv(DB_ENV, str(db_path))
        for name, value in env.items():
            m.setenv(name, value)
        _purge_app_modules(m)
        try:
            module = importlib.import_module("app.main")
            from fastapi.testclient import TestClient
        except ImportError as exc:
            pytest.fail(f"A4: cannot import app.main: {exc!r}")
        with TestClient(module.app) as client:
            status = client.get("/healthz").status_code
        _purge_app_modules(m)
        return int(status)


def _import_catalog(db_path: Path) -> None:
    env = {**os.environ, DB_ENV: str(db_path)}
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"A4 setup: catalog import failed: {result.stderr[-500:]}"


def _dish_ids(conn: sqlite3.Connection) -> list[int]:
    return [int(r[0]) for r in conn.execute("SELECT id FROM dishes ORDER BY name_en")]


def _write_plan(db_path: Path, version: int, offset: int) -> None:
    """Write week plan `version` for WEEK: one main per lunch and dinner, rotated by offset."""
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        ids = _dish_ids(conn)
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (?, ?, ?, ?)",
            (version, f"2026-12-1{version}T15:30:00+00:00", "week_plan", "{}"),
        )
        for i, day in enumerate(WEEK):
            for j, slot in enumerate(("lunch", "dinner")):
                dish = ids[(i * 2 + j + offset) % len(ids)]
                updated = conn.execute(
                    "UPDATE meals SET dish_id = ?, plan_version = ?, "
                    "row_version = row_version + 1 "
                    "WHERE date = ? AND slot = ? AND position = 0",
                    (dish, version, day.isoformat(), slot),
                ).rowcount
                if not updated:
                    conn.execute(
                        "INSERT INTO meals (date, slot, position, dish_id, plan_version, "
                        "row_version, locked, status, reason) "
                        "VALUES (?, ?, 0, ?, ?, 1, 0, 'planned', 'variety')",
                        (day.isoformat(), slot, dish, version),
                    )


def _week_plan(db_path: Path) -> list[tuple[Any, ...]]:
    """The rows the kitchen's week view is drawn from (tech-design 8, week.json)."""
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(
            "SELECT m.date, m.slot, m.position, m.dish_id, d.name_en, d.name_ta, d.photo_path, "
            "m.plan_version, m.row_version, m.locked, m.status, m.reason "
            "FROM meals m JOIN dishes d ON d.id = m.dish_id "
            "ORDER BY m.date, m.slot, m.position"
        ).fetchall()


def _table(db_path: Path, table: str) -> list[tuple[Any, ...]]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()  # noqa: S608


def _dump(db_path: Path) -> list[str]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return list(conn.iterdump())


def _write_media(db_dir: Path) -> None:
    for rel, data in MEDIA_FILES.items():
        path = db_dir / "media" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _media(db_dir: Path) -> dict[str, bytes]:
    root = db_dir / "media"
    if not root.exists():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink()
    }


def _tree(directory: Path) -> dict[str, bytes | None]:
    """Every path under `directory` with its bytes (None for directories)."""
    out: dict[str, bytes | None] = {}
    for p in sorted(directory.rglob("*")):
        rel = p.relative_to(directory).as_posix()
        out[rel] = p.read_bytes() if p.is_file() and not p.is_symlink() else None
    return out


def _make_live(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A migrated live database with the catalog, plan v1 and media; returns its path."""
    live = tmp / "live"
    live.mkdir()
    db = live / "ladle.db"
    _boot_app(db, monkeypatch, {})
    _import_catalog(db)
    _write_plan(db, version=1, offset=0)
    _write_media(live)
    (live / "not-media.txt").write_bytes(b"a3 file next to the database, outside media/")
    return db


def _members(archive: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return tar.getmembers()


def _member_bytes(archive: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        handle = tar.extractfile(name)
        assert handle is not None, f"A4: archive member {name} is not a regular file"
        return handle.read()


def _schema_db(path: Path, with_migrations: bool = True) -> bytes:
    """A small valid SQLite database (optionally with schema_migrations); returns its bytes."""
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE a3_t (x INTEGER)")
        conn.execute("INSERT INTO a3_t VALUES (1)")
        if with_migrations:
            conn.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, "
                "sha256 TEXT, applied_at TEXT)"
            )
            conn.execute("INSERT INTO schema_migrations VALUES (1, 'init', 'x', 'y')")
    return path.read_bytes()


def _tar(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return buf.getvalue()


def _file(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.REGTYPE
    info.mode = 0o644
    return info


def _special(name: str, kind: bytes, target: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info


# --- A4.1 archive ----------------------------------------------------------------------


def test_A4_1_backup_archive_holds_only_db_and_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One gzipped tar named by the IST date: `ladle.db` plus regular files under `media/`.

    The file next to the database outside media/, a symlink inside media/ and SQLite's WAL
    and SHM files are not in it; the copied database passes integrity_check and matches the
    live one.
    """
    db = _make_live(tmp_path, monkeypatch)
    outside = tmp_path / "outside-secret.txt"
    outside.write_bytes(b"a3 file a media symlink points at; must not be backed up")
    (db.parent / "media" / "link.jpg").symlink_to(outside)
    mod = _backup_mod()
    store = MemStore()
    with _frozen(NIGHT_2):
        key = _attr(mod, "backup")(db, store)

    assert key == KEY_2, f"A4: backup key {key!r}; the IST date of 2026-12-13 02:00 is {KEY_2}"
    assert list(store.blobs) == [KEY_2], f"A4: store holds {list(store.blobs)}"
    archive = store.blobs[KEY_2]
    members = _members(archive)
    names = sorted(m.name for m in members)
    expected = sorted(["ladle.db", *(f"media/{rel}" for rel in MEDIA_FILES)])
    assert names == expected, f"A4: archive members {names}, expected {expected}"
    assert all(m.isreg() for m in members), "A4: every archive member must be a regular file"

    copy = tmp_path / "copy.db"
    copy.write_bytes(_member_bytes(archive, "ladle.db"))
    with contextlib.closing(sqlite3.connect(copy)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert _dump(copy) == _dump(db), "A4: the backed-up database differs from the live one"
    for rel, data in MEDIA_FILES.items():
        assert _member_bytes(archive, f"media/{rel}") == data, f"A4: media/{rel} differs"


def test_A4_1_backup_without_media_dir_holds_only_db(tmp_path: Path) -> None:
    db = tmp_path / "ladle.db"
    _schema_db(db)
    store = MemStore()
    with _frozen(NIGHT_1):
        key = _attr(_backup_mod(), "backup")(db, store)
    assert key == KEY_1
    assert [m.name for m in _members(store.blobs[KEY_1])] == ["ladle.db"]


def test_A4_1_backup_is_consistent_while_app_holds_wal_writes(tmp_path: Path) -> None:
    """A committed write still only in the WAL (the app's connection open, no checkpoint)
    is in the backup, and no -wal or -shm file is."""
    db = tmp_path / "ladle.db"
    _schema_db(db)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("PRAGMA wal_autocheckpoint=0")
        with conn:
            conn.executemany("INSERT INTO a3_t VALUES (?)", [(i,) for i in range(2, 202)])
        assert Path(f"{db}-wal").stat().st_size > 0, "A4 setup: the write is not in the WAL"
        store = MemStore()
        with _frozen(NIGHT_1):
            _attr(_backup_mod(), "backup")(db, store)
    finally:
        conn.close()
    archive = store.blobs[KEY_1]
    names = [m.name for m in _members(archive)]
    assert not [n for n in names if n.endswith(("-wal", "-shm"))], f"A4: archive has {names}"
    copy = tmp_path / "copy.db"
    copy.write_bytes(_member_bytes(archive, "ladle.db"))
    with contextlib.closing(sqlite3.connect(copy)) as c:
        count = c.execute("SELECT count(*) FROM a3_t").fetchone()[0]
    assert count == 201, f"A4: backup has {count} rows of 201; WAL writes were left out"


# --- A4.2 schedule: idempotent, prune, failures ----------------------------------------


def test_A4_2_backup_is_idempotent_by_date(tmp_path: Path) -> None:
    db = tmp_path / "ladle.db"
    _schema_db(db)
    store = MemStore()
    backup = _attr(_backup_mod(), "backup")
    with _frozen(NIGHT_1):
        first = backup(db, store)
        second = backup(db, store)
    assert first == second == KEY_1
    assert store.puts == [KEY_1], f"A4: a second backup on one date uploaded again: {store.puts}"
    with _frozen(NIGHT_2):
        assert backup(db, store) == KEY_2
    assert store.puts == [KEY_1, KEY_2]


def test_A4_2_prune_keeps_30_dates_and_other_names(tmp_path: Path) -> None:
    """Today 2026-12-13 IST: 2026-11-13 (30 days before) and older go; 2026-11-14 stays;
    keys not named ladle-YYYY-MM-DD.tar.gz are never touched."""
    db = tmp_path / "ladle.db"
    _schema_db(db)
    store = MemStore()
    old = ["ladle-2026-11-13.tar.gz", "ladle-2026-10-01.tar.gz", "ladle-2025-12-13.tar.gz"]
    kept = ["ladle-2026-11-14.tar.gz", "ladle-2026-12-12.tar.gz"]
    other = [
        "notes.txt",
        "ladle-latest.tar.gz",
        "ladle-2026-01-01.tar.gz.part",
        "old-ladle-2026-01-01.tar.gz",
        "ladle-2026-1-1.tar.gz",
    ]
    for key in old + kept + other:
        store.blobs[key] = b"a3 placeholder"
    with _frozen(NIGHT_2):
        _attr(_backup_mod(), "backup")(db, store)
    assert sorted(store.deletes) == sorted(old), f"A4: pruned {sorted(store.deletes)}"
    assert sorted(store.blobs) == sorted([KEY_2, *kept, *other])


def test_A4_2_failed_put_leaves_no_key_and_next_run_retries(tmp_path: Path) -> None:
    db = tmp_path / "ladle.db"
    _schema_db(db)
    backup = _attr(_backup_mod(), "backup")
    failing = MemStore(fail_put=True)
    with _frozen(NIGHT_1), pytest.raises(Exception):  # noqa: B017, PT011
        backup(db, failing)
    assert KEY_1 not in failing.keys(), "A4: a failed put left today's key in the store"
    failing.fail_put = False
    with _frozen(NIGHT_1):
        assert backup(db, failing) == KEY_1
    assert KEY_1 in failing.keys(), "A4: the next run after a failed put did not upload"


def test_A4_2_corrupt_database_is_not_uploaded(tmp_path: Path) -> None:
    """A snapshot failing PRAGMA integrity_check raises and uploads nothing."""
    db = tmp_path / "ladle.db"
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE a3_t (x INTEGER, y TEXT)")
        conn.execute("CREATE INDEX a3_i ON a3_t (y)")
        conn.executemany(
            "INSERT INTO a3_t VALUES (?, ?)", [(i, f"a3-row-{i:05d}") for i in range(300)]
        )
    # Point the index at another column: its entries no longer match the table, so
    # integrity_check reports missing rows, and an online copy carries the damage over.
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX a3_i ON a3_t (x)' WHERE name = 'a3_i'"
        )
    with contextlib.closing(sqlite3.connect(db)) as conn:
        verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
    assert verdict != "ok", "A4 setup: the corrupted fixture still passes integrity_check"

    store = MemStore()
    with _frozen(NIGHT_1), pytest.raises(Exception):  # noqa: B017, PT011
        _attr(_backup_mod(), "backup")(db, store)
    assert store.puts == [], "A4: a database failing integrity_check was uploaded"


# --- A4.3 restore ----------------------------------------------------------------------


def _two_nights(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: Any) -> Path:
    """Live db: plan v1 backed up on NIGHT_1, plan v2 on NIGHT_2. Returns the live db."""
    db = _make_live(tmp_path, monkeypatch)
    backup = _attr(_backup_mod(), "backup")
    with _frozen(NIGHT_1):
        assert backup(db, store) == KEY_1
    _write_plan(db, version=2, offset=1)
    with _frozen(NIGHT_2):
        assert backup(db, store) == KEY_2
    return db


def test_A4_3_restore_latest_rebuilds_db_and_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """key=None takes the newest backup by date, not by the order the store lists keys."""
    store = MemStore()
    db = _two_nights(tmp_path, monkeypatch, store)
    v2_dump = _dump(db)
    # Store order puts the older date last, and a key with another name holds junk.
    store.blobs = {
        KEY_2: store.blobs[KEY_2],
        "ladle-2026-12-31.tar.gz.part": b"not an archive",
        KEY_1: store.blobs[KEY_1],
    }
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    key = _attr(_backup_mod(), "restore")(store, fresh / "ladle.db")
    assert key == KEY_2, f"A4: restore took {key!r}; newest by date is {KEY_2}"
    assert _dump(fresh / "ladle.db") == v2_dump, "A4: restored database differs from the backup"
    assert _media(fresh) == MEDIA_FILES, "A4: restored media differs from the backup"
    assert not (fresh / "not-media.txt").exists()


def test_A4_3_restore_exact_key_and_into_empty_media_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemStore()
    db = _make_live(tmp_path, monkeypatch)
    backup = _attr(_backup_mod(), "backup")
    with _frozen(NIGHT_1):
        backup(db, store)
    v1_plan = _week_plan(db)
    _write_plan(db, version=2, offset=1)
    with _frozen(NIGHT_2):
        backup(db, store)
    assert _week_plan(db) != v1_plan, "A4 setup: plan v2 equals plan v1"

    fresh = tmp_path / "fresh"
    (fresh / "media").mkdir(parents=True)  # an empty media dir is allowed
    key = _attr(_backup_mod(), "restore")(store, fresh / "ladle.db", key=KEY_1)
    assert key == KEY_1
    assert _week_plan(fresh / "ladle.db") == v1_plan, "A4: restore by key gave another plan"
    assert _media(fresh) == MEDIA_FILES


# --- A4.4 restore refusals -------------------------------------------------------------


def _restore_error(mod: ModuleType) -> type[BaseException]:
    err = _attr(mod, "RestoreError")
    assert isinstance(err, type) and issubclass(err, Exception)
    return err


def _assert_refused(tmp_path: Path, store: Any, prepare: Callable[[Path], None]) -> None:
    """restore() into tmp/fresh raises RestoreError and leaves tmp/ exactly as it was."""
    mod = _backup_mod()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    prepare(fresh)
    before = _tree(tmp_path)
    with pytest.raises(_restore_error(mod)):
        _attr(mod, "restore")(store, fresh / "ladle.db")
    assert _tree(tmp_path) == before, "A4: a refused restore changed the target"


def _valid_db_bytes(tmp_path: Path) -> bytes:
    scratch = tmp_path.parent / f"{tmp_path.name}-scratch"
    scratch.mkdir(exist_ok=True)
    return _schema_db(scratch / f"{uuid.uuid4().hex}.db")


def test_A4_4_refuses_existing_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemStore()
    _two_nights(tmp_path, monkeypatch, store)

    def prepare(fresh: Path) -> None:
        (fresh / "ladle.db").write_bytes(b"a3 existing database, must stay")

    target = tmp_path / "target"
    target.mkdir()
    _assert_refused(target, store, prepare)


def test_A4_4_refuses_non_empty_media_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemStore()
    _two_nights(tmp_path, monkeypatch, store)

    def prepare(fresh: Path) -> None:
        (fresh / "media").mkdir()
        (fresh / "media" / "existing.jpg").write_bytes(b"a3 existing photo, must stay")

    target = tmp_path / "target"
    target.mkdir()
    _assert_refused(target, store, prepare)


def test_A4_4_refuses_empty_store(tmp_path: Path) -> None:
    store = MemStore()
    store.blobs["notes.txt"] = b"a3 not a backup"
    _assert_refused(tmp_path, store, lambda fresh: None)


@pytest.mark.parametrize(
    "case",
    [
        "parent_path",
        "absolute_path",
        "nested_parent_path",
        "symlink",
        "hardlink",
        "device",
        "fifo",
        "directory_outside_media",
        "extra_top_level_file",
        "missing_db",
        "db_not_sqlite",
        "db_without_schema_migrations",
    ],
)
def test_A4_4_refuses_unsafe_or_broken_archive(tmp_path: Path, case: str) -> None:
    good = _valid_db_bytes(tmp_path)
    escape_abs = tmp_path.parent / f"a3-escaped-{uuid.uuid4().hex}.txt"
    photo = b"a3 synthetic photo"
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = [
        (_file("ladle.db"), good),
        (_file("media/photos/a.jpg"), photo),
    ]
    extra: dict[str, list[tuple[tarfile.TarInfo, bytes | None]]] = {
        "parent_path": [(_file("../a3-escaped.txt"), b"x")],
        "absolute_path": [(_file(str(escape_abs)), b"x")],
        "nested_parent_path": [(_file("media/../../a3-escaped.txt"), b"x")],
        "symlink": [(_special("media/link.jpg", tarfile.SYMTYPE, "/etc/hostname"), None)],
        "hardlink": [(_special("media/hard.jpg", tarfile.LNKTYPE, "ladle.db"), None)],
        "device": [(_special("media/dev", tarfile.CHRTYPE), None)],
        "fifo": [(_special("media/fifo", tarfile.FIFOTYPE), None)],
        "directory_outside_media": [(_special("other", tarfile.DIRTYPE), None)],
        "extra_top_level_file": [(_file("secrets.env"), b"A3_FAKE=1")],
    }
    if case in extra:
        entries += extra[case]
    elif case == "missing_db":
        entries = entries[1:]
    elif case == "db_not_sqlite":
        entries[0] = (_file("ladle.db"), b"a3 this is not a SQLite database at all" * 50)
    elif case == "db_without_schema_migrations":
        scratch = tmp_path.parent / f"{tmp_path.name}-nomig"
        scratch.mkdir(exist_ok=True)
        entries[0] = (_file("ladle.db"), _schema_db(scratch / "n.db", with_migrations=False))
    store = MemStore()
    store.blobs[KEY_2] = _tar(entries)
    _assert_refused(tmp_path, store, lambda fresh: None)
    assert not (tmp_path.parent / "a3-escaped.txt").exists(), "A4: `..` escaped the target"
    assert not escape_abs.exists(), "A4: an absolute archive path was written"


# --- A4.5 stores -----------------------------------------------------------------------


def test_A4_5_dir_store_round_trip(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    store = _attr(_backup_mod(), "DirStore")(root)
    src = tmp_path / "src.tar.gz"
    src.write_bytes(b"a3 archive bytes")
    store.put(KEY_1, src)
    assert list(store.keys()) == [KEY_1]
    assert any(p.is_file() for p in root.rglob("*")), "A4: DirStore wrote nothing under root"
    dest = tmp_path / "dest.tar.gz"
    store.get(KEY_1, dest)
    assert dest.read_bytes() == b"a3 archive bytes"
    store.delete(KEY_1)
    assert list(store.keys()) == []


def test_A4_5_store_from_env_picks_dir_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _backup_mod()
    monkeypatch.setenv(DIR_ENV, str(tmp_path))
    store = _attr(mod, "store_from_env")()
    assert isinstance(store, _attr(mod, "DirStore")), f"A4: got {type(store).__name__}"


def test_A4_5_store_from_env_names_missing_settings_never_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _backup_mod()
    err = _attr(mod, "BackupConfigError")
    with pytest.raises(err) as none_set:
        _attr(mod, "store_from_env")()
    for name in BUCKET_ENV:
        assert name in str(none_set.value), f"A4: the error does not name {name}"

    values = {
        "BUCKET_NAME": "a3-fake-bucket-" + uuid.uuid4().hex,
        "AWS_ACCESS_KEY_ID": "a3-fake-id-" + uuid.uuid4().hex,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(err) as partial:
        _attr(mod, "store_from_env")()
    text = str(partial.value)
    for name in ("AWS_ENDPOINT_URL_S3", "AWS_SECRET_ACCESS_KEY"):
        assert name in text, f"A4: the error does not name the missing {name}"
    for value in values.values():
        assert value not in text, "A4: the config error printed a setting's value"


# --- A4.6 job --------------------------------------------------------------------------


def test_A4_6_backup_is_a_registered_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = _import("app.jobs", "the job registry, F5")
    jobs.load_all()
    assert "app.backup" in jobs.JOB_MODULES, "A4: app.backup is not in jobs.JOB_MODULES"
    assert "backup" in jobs.JOBS, "A4: job `backup` is not registered after jobs.load_all()"

    db = tmp_path / "ladle.db"
    _schema_db(db)
    root = tmp_path / "store"
    root.mkdir()
    monkeypatch.setenv(DIR_ENV, str(root))
    with _frozen(NIGHT_2):
        jobs.run("backup", db)
    keys = list(_attr(_backup_mod(), "DirStore")(root).keys())
    assert keys == [KEY_2], f"A4: the backup job left {keys} in the store"


# --- A4.7 command line -----------------------------------------------------------------


def _cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {
        k: v for k, v in os.environ.items() if k not in {DB_ENV, RESTORE_ENV, DIR_ENV, *BUCKET_ENV}
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "app.backup", *args],
        cwd=REPO_ROOT,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines, "A4: the command printed nothing; the key must be on the last line"
    return lines[-1]


def test_A4_7_cli_backup_list_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _backup_mod()  # fail with the import reason first
    db = _make_live(tmp_path, monkeypatch)
    root = tmp_path / "store"
    root.mkdir()
    env = {DB_ENV: str(db), DIR_ENV: str(root)}

    made = _cli(["backup"], env)
    assert made.returncode == 0, f"A4: backup exited {made.returncode}: {made.stderr[-500:]}"
    key = _last(made.stdout)
    assert KEY_RE.match(key), f"A4: backup's last line {key!r} is not a backup key"

    listed = _cli(["list"], env)
    assert listed.returncode == 0
    assert [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()] == [key]

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    done = _cli(["restore", "--to", str(fresh / "ladle.db")], {DIR_ENV: str(root)})
    assert done.returncode == 0, f"A4: restore exited {done.returncode}: {done.stderr[-500:]}"
    assert _last(done.stdout) == key
    assert _week_plan(fresh / "ladle.db") == _week_plan(db)
    assert _media(fresh) == MEDIA_FILES

    by_key = tmp_path / "fresh2"
    by_key.mkdir()
    keyed = _cli(["restore", "--to", str(by_key / "ladle.db"), "--key", key], {DIR_ENV: str(root)})
    assert keyed.returncode == 0 and _last(keyed.stdout) == key

    refused = _cli(["restore", "--to", str(db)], {DIR_ENV: str(root)})
    assert refused.returncode == 1, f"A4: restore over a live database exited {refused.returncode}"

    for result in (made, listed, done, keyed, refused):
        assert PRIVATE_MARKER not in result.stdout + result.stderr, (
            "A4: the command printed database contents"
        )


@pytest.mark.parametrize(
    "args",
    [[], ["bogus"], ["restore"], ["restore", "--to"]],
    ids=["no_command", "unknown_command", "restore_without_to", "to_without_path"],
)
def test_A4_7_cli_usage_problems_exit_2(tmp_path: Path, args: list[str]) -> None:
    _backup_mod()
    result = _cli(args, {DIR_ENV: str(tmp_path)})
    assert result.returncode == 2, f"A4: {args} exited {result.returncode}, expected 2"


def test_A4_7_cli_missing_settings_exit_2_without_values(tmp_path: Path) -> None:
    _backup_mod()
    db = tmp_path / "ladle.db"
    _schema_db(db)
    secret = "a3-fake-bucket-" + uuid.uuid4().hex
    no_store = _cli(["backup"], {DB_ENV: str(db), "BUCKET_NAME": secret})
    assert no_store.returncode == 2, f"A4: backup without a store exited {no_store.returncode}"
    assert secret not in no_store.stdout + no_store.stderr, "A4: a setting's value was printed"
    assert "AWS_SECRET_ACCESS_KEY" in no_store.stdout + no_store.stderr

    no_db = _cli(["backup"], {DIR_ENV: str(tmp_path)})
    assert no_db.returncode == 2, f"A4: backup without {DB_ENV} exited {no_db.returncode}"


def test_A4_7_script_wrappers_exist() -> None:
    for name in ("backup.py", "restore.py"):
        assert (REPO_ROOT / "scripts" / name).is_file(), f"A4: scripts/{name} is missing"


# --- A4.8 the dry run: restore into a fresh volume -------------------------------------


@pytest.fixture
def two_nights(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A live app volume backed up on two nights into a DirStore."""
    root = tmp_path / "store"
    root.mkdir()
    mod = _backup_mod()
    store = _attr(mod, "DirStore")(root)
    db = _make_live(tmp_path, monkeypatch)
    backup = _attr(mod, "backup")
    with _frozen(NIGHT_1):
        assert backup(db, store) == KEY_1
    v1 = _week_plan(db)
    _write_plan(db, version=2, offset=1)
    with _frozen(NIGHT_2):
        assert backup(db, store) == KEY_2
    yield {
        "root": root,
        "db": db,
        "v1": v1,
        "v2": _week_plan(db),
        "dishes": _table(db, "dishes"),
        "plans": _table(db, "plans"),
    }


@pytest.mark.parametrize("restore_value", ["latest", KEY_2], ids=["latest", "exact_key"])
def test_A4_8_fresh_volume_starts_with_same_week_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    two_nights: dict[str, Any],
    restore_value: str,
) -> None:
    """The dry run (D6): a new, empty volume, LADLE_RESTORE set -> the app restores last
    night's backup at startup, serves, and has the same week plan, catalog, plan history and
    media as the volume that was backed up."""
    assert two_nights["v1"] != two_nights["v2"], "A4 setup: the two nights' plans are equal"
    volume = tmp_path / "new-volume"
    volume.mkdir()
    status = _boot_app(
        volume / "ladle.db",
        monkeypatch,
        {RESTORE_ENV: restore_value, DIR_ENV: str(two_nights["root"])},
    )
    assert status in (200, 503), f"A4: the restored app answered /healthz with {status}"
    db = volume / "ladle.db"
    assert db.is_file(), "A4: startup did not restore a database into the fresh volume"
    assert _week_plan(db) == two_nights["v2"], "A4: the restored week plan is not last night's"
    assert _table(db, "dishes") == two_nights["dishes"]
    assert _table(db, "plans") == two_nights["plans"]
    assert _media(volume) == MEDIA_FILES, "A4: photos and audio were not restored"
    # prd 8.1 has no event for an operations job (tech-design 11.1): restoring adds none.
    assert _table(db, "events") == _table(two_nights["db"], "events")


def test_A4_8_fresh_volume_restores_an_older_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, two_nights: dict[str, Any]
) -> None:
    volume = tmp_path / "new-volume"
    volume.mkdir()
    _boot_app(
        volume / "ladle.db", monkeypatch, {RESTORE_ENV: KEY_1, DIR_ENV: str(two_nights["root"])}
    )
    assert _week_plan(volume / "ladle.db") == two_nights["v1"]


def test_A4_8_existing_database_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, two_nights: dict[str, Any]
) -> None:
    """LADLE_RESTORE left set on a volume that already has data is ignored."""
    db = two_nights["db"]
    _write_plan(db, version=3, offset=2)  # newer than any backup
    v3 = _week_plan(db)
    assert v3 != two_nights["v2"]
    media_before = _media(db.parent)
    (db.parent / "media" / "photos" / "new-after-backup.jpg").write_bytes(b"a3 newer photo")
    _boot_app(db, monkeypatch, {RESTORE_ENV: "latest", DIR_ENV: str(two_nights["root"])})
    assert _week_plan(db) == v3, "A4: startup overwrote live data with a backup"
    after = _media(db.parent)
    assert after == {**media_before, "photos/new-after-backup.jpg": b"a3 newer photo"}


@pytest.mark.parametrize("case", ["empty_store", "unknown_key", "no_store_settings"])
def test_A4_8_failed_restore_stops_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """No empty database is created when the restore fails: startup raises instead."""
    _backup_mod()
    root = tmp_path / "store"
    root.mkdir()
    env = {
        "empty_store": {RESTORE_ENV: "latest", DIR_ENV: str(root)},
        "unknown_key": {RESTORE_ENV: "ladle-2020-01-01.tar.gz", DIR_ENV: str(root)},
        "no_store_settings": {RESTORE_ENV: "latest"},
    }[case]
    if case == "unknown_key":
        db = tmp_path / "src.db"
        _schema_db(db)
        with _frozen(NIGHT_1):
            _attr(_backup_mod(), "backup")(db, _attr(_backup_mod(), "DirStore")(root))
    volume = tmp_path / "new-volume"
    volume.mkdir()
    with pytest.raises(Exception):  # noqa: B017, PT011
        _boot_app(volume / "ladle.db", monkeypatch, env)
    leftovers = sorted(p.name for p in volume.iterdir())
    assert not (volume / "ladle.db").exists(), f"A4: a failed restore left {leftovers}"
