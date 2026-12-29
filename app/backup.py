"""Nightly backup and restore of the database and media (issue A3, tech-design 11 and 11.1).

A backup is one gzipped tar, `ladle-YYYY-MM-DD.tar.gz` (the IST date), holding `ladle.db`, a
consistent copy taken with SQLite's online backup API while the app runs, and every regular
file under `media/` next to the database. Backups go to a store: `DirStore` (a local
directory, for tests, dry runs and replay) or `BucketStore` (the backup bucket, S3 API).
`store_from_env()` picks one from the environment.

`backup` is idempotent by date and prunes backups 30 or more days old. `restore` refuses to
write over anything, checks every archive member and the restored database, and moves files
into place only after every check passes. The app calls `restore` at startup when
`LADLE_RESTORE` is set and the database file does not exist yet (restore into a fresh volume).

Command line (also through `scripts/backup.py` and `scripts/restore.py`):

    python -m app.backup backup                       # database from LADLE_DB_PATH
    python -m app.backup restore --to <db path> [--key <key>]
    python -m app.backup list

Output never holds database contents or setting values. Exit 0 done, 1 failed, 2 usage.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Iterator, Sequence
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from app import clock, db, jobs

DIR_ENV = "LADLE_BACKUP_DIR"
RESTORE_ENV = "LADLE_RESTORE"
# Names `fly storage create` set on the app (verified 10 Dec; it also sets AWS_REGION).
BUCKET_ENV = ("BUCKET_NAME", "AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")

DB_MEMBER = "ladle.db"
MEDIA_DIR = "media"
KEEP_DAYS = 30
_SIDE_FILES = ("-wal", "-shm", "-journal")

KEY_RE = re.compile(r"^ladle-(\d{4})-(\d{2})-(\d{2})\.tar\.gz$")
# A name DirStore will write: no path separators, no leading dot (its temporary files).
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


# Size of the newest archive this process stored, for the daily checks (11.6): asking the bucket
# would load its client a second time. None until a backup has run since the start.
last_bytes: int | None = None


class BackupConfigError(RuntimeError):
    """No usable store is configured; the message names settings, never their values."""


class RestoreError(RuntimeError):
    """A restore was refused; nothing was written."""


class Store(Protocol):
    def put(self, key: str, path: Path) -> None: ...
    def get(self, key: str, dest: Path) -> None: ...
    def keys(self) -> list[str]: ...
    def delete(self, key: str) -> None: ...


# --- stores ------------------------------------------------------------------------------


class DirStore:
    """Backups as files in one local directory. Touches no network."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        if not self.root.is_dir():
            raise BackupConfigError(f"{DIR_ENV} does not name an existing directory")

    def _path(self, key: str) -> Path:
        if not _SAFE_NAME.match(key):
            raise ValueError("backup key must be a plain file name")
        return self.root / key

    def put(self, key: str, path: Path) -> None:
        final = self._path(key)
        partial = self.root / f".{key}.{uuid.uuid4().hex}.part"
        try:
            shutil.copyfile(path, partial)
            os.replace(partial, final)
        finally:
            partial.unlink(missing_ok=True)

    def get(self, key: str, dest: Path) -> None:
        shutil.copyfile(self._path(key), dest)

    def keys(self) -> list[str]:
        return sorted(
            p.name
            for p in self.root.iterdir()
            if p.is_file() and not p.is_symlink() and not p.name.startswith(".")
        )

    def delete(self, key: str) -> None:
        self._path(key).unlink()


class BucketStore:
    """Backups in the backup bucket through the S3 API (Tigris on Fly, tech-design 11.1).

    `client` is an S3 client (boto3); tests pass a fake. The bucket, its host and its secrets
    wait on Kirushanth's approval, so boto3 is imported only when a client is built here.
    """

    def __init__(self, bucket: str, client: Any) -> None:
        self.bucket = bucket
        self.client = client

    @classmethod
    def from_settings(cls, bucket: str, endpoint: str, key_id: str, secret: str) -> BucketStore:
        try:
            import boto3  # type: ignore[import-untyped,import-not-found,unused-ignore]
        except ImportError as exc:
            raise BackupConfigError(
                "the bucket settings are set but boto3 is not installed"
            ) from exc
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=key_id,
            aws_secret_access_key=secret,
            region_name=os.environ.get("AWS_REGION", "auto"),
        )
        return cls(bucket, client)

    def put(self, key: str, path: Path) -> None:
        self.client.upload_file(str(path), self.bucket, key)

    def get(self, key: str, dest: Path) -> None:
        self.client.download_file(self.bucket, key, str(dest))

    def keys(self) -> list[str]:
        out: list[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket):
            out.extend(str(item["Key"]) for item in page.get("Contents", []))
        return sorted(out)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def store_from_env() -> Store:
    """`LADLE_BACKUP_DIR` → DirStore; all four bucket settings → BucketStore; else refuse."""
    directory = os.environ.get(DIR_ENV, "").strip()
    if directory:
        return DirStore(directory)
    values = {name: os.environ.get(name, "").strip() for name in BUCKET_ENV}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise BackupConfigError(
            f"no backup store: set {DIR_ENV}, or all of {', '.join(BUCKET_ENV)} "
            f"(missing: {', '.join(missing)})"
        )
    return BucketStore.from_settings(*(values[name] for name in BUCKET_ENV))


# --- keys --------------------------------------------------------------------------------


def key_for(day: date) -> str:
    return f"ladle-{day.isoformat()}.tar.gz"


def _key_date(key: str) -> date | None:
    match = KEY_RE.match(key)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def backup_keys(store: Store) -> list[str]:
    """Backup keys in the store, oldest date first; other names are left out."""
    dated = [(d, k) for k in store.keys() if (d := _key_date(k)) is not None]
    return [k for _, k in sorted(dated)]


# --- backup ------------------------------------------------------------------------------


def _integrity_ok(conn: sqlite3.Connection) -> bool:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return len(rows) == 1 and rows[0][0] == "ok"


def _snapshot(db_path: Path, dest: Path) -> None:
    """Copy the live database with the online backup API into one self-contained file."""
    if not db_path.is_file():
        raise FileNotFoundError("the database file does not exist")
    with (
        contextlib.closing(sqlite3.connect(db_path)) as src,
        contextlib.closing(sqlite3.connect(dest)) as dst,
    ):
        src.execute("PRAGMA busy_timeout = 5000")
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
        if not _integrity_ok(dst):
            raise RuntimeError("the database snapshot failed PRAGMA integrity_check")


def _media_files(media_root: Path) -> Iterator[tuple[Path, str]]:
    """Regular files under media_root (no links followed), with their archive names."""
    if not media_root.is_dir() or media_root.is_symlink():
        return
    for dirpath, dirnames, filenames in os.walk(media_root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(media_root).as_posix()
            yield path, f"{MEDIA_DIR}/{rel}"


def _add_file(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    info = tarfile.TarInfo(arcname)
    info.type = tarfile.REGTYPE
    info.mode = 0o644
    stat = path.stat()
    info.size = stat.st_size
    info.mtime = int(stat.st_mtime)
    with path.open("rb") as handle:
        tar.addfile(info, handle)


def backup(db_path: Path, store: Store) -> str:
    """Back up the database and media to `store` once per IST date; return today's key."""
    global last_bytes
    today = clock.now_ist().date()
    key = key_for(today)
    existing = store.keys()
    if key not in existing:
        with tempfile.TemporaryDirectory(prefix="ladle-backup-") as tmp:
            snap = Path(tmp) / DB_MEMBER
            _snapshot(Path(db_path), snap)
            archive = Path(tmp) / key
            with (
                archive.open("wb") as raw,
                gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz,
                tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar,
            ):
                _add_file(tar, snap, DB_MEMBER)
                for path, arcname in _media_files(Path(db_path).parent / MEDIA_DIR):
                    _add_file(tar, path, arcname)
            store.put(key, archive)
            last_bytes = archive.stat().st_size
    _prune(store, today, existing)
    return key


def _prune(store: Store, today: date, keys: list[str]) -> None:
    cutoff = today - timedelta(days=KEEP_DAYS)
    for old in keys:
        day = _key_date(old)
        if day is not None and day <= cutoff:
            store.delete(old)


# --- restore -----------------------------------------------------------------------------


def _check_member(info: tarfile.TarInfo, seen: set[str]) -> None:
    name = info.name
    parts = PurePosixPath(name).parts
    if not name or name.startswith("/") or "\\" in name or ".." in parts:
        raise RestoreError("the archive holds an unsafe path")
    if name in seen:
        raise RestoreError("the archive holds a path twice")
    seen.add(name)
    in_media = parts[0] == MEDIA_DIR
    if info.isdir():
        if not in_media:
            raise RestoreError("the archive holds a directory outside media/")
        return
    if not info.isreg():
        raise RestoreError("the archive holds a link, device or other special file")
    if name == DB_MEMBER:
        return
    if not in_media or len(parts) < 2:
        raise RestoreError("the archive holds a file other than ladle.db and media/")


def _check_restored_db(path: Path) -> None:
    try:
        with contextlib.closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        ) as conn:
            if not _integrity_ok(conn):
                raise RestoreError("the restored database failed PRAGMA integrity_check")
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
    except sqlite3.DatabaseError as exc:
        raise RestoreError("the restored ladle.db is not a usable SQLite database") from exc
    if row is None:
        raise RestoreError("the restored database has no schema_migrations table")


def restore(store: Store, db_path: Path, key: str | None = None) -> str:
    """Restore backup `key` (None = newest by date) into `db_path`; return the key."""
    db_path = Path(db_path)
    target_dir = db_path.parent
    media_target = target_dir / MEDIA_DIR
    if db_path.exists() or db_path.is_symlink():
        raise RestoreError("a database already exists at the target; restore never overwrites")
    # A leftover WAL or journal from a deleted database would be replayed onto the restored
    # file the first time SQLite opens it, silently replacing the restored data.
    for suffix in _SIDE_FILES:
        side = db_path.with_name(db_path.name + suffix)
        if side.exists() or side.is_symlink():
            raise RestoreError(f"a {suffix} file is at the target; remove it before restoring")
    if not target_dir.is_dir():
        raise RestoreError("the target directory does not exist")
    if media_target.is_symlink() or media_target.exists():
        if not media_target.is_dir() or media_target.is_symlink() or any(media_target.iterdir()):
            raise RestoreError("media/ at the target is not empty; restore never overwrites")

    available = backup_keys(store)
    if key is None:
        if not available:
            raise RestoreError("the store holds no backup")
        key = available[-1]
    elif key not in available:
        raise RestoreError("the store has no backup with that key")

    staging = target_dir / f".restore-{uuid.uuid4().hex}"
    staging.mkdir()
    try:
        archive = staging / "archive.tar.gz"
        store.get(key, archive)
        out = staging / "out"
        out.mkdir()
        try:
            with tarfile.open(archive, mode="r:gz") as tar:
                members = tar.getmembers()
                seen: set[str] = set()
                for info in members:
                    _check_member(info, seen)
                if DB_MEMBER not in seen:
                    raise RestoreError("the archive holds no ladle.db")
                tar.extractall(out, members=members, filter="data")
        except (tarfile.TarError, EOFError, OSError, gzip.BadGzipFile) as exc:
            raise RestoreError("the backup is not a readable archive") from exc
        _check_restored_db(out / DB_MEMBER)

        # Every check passed: move media first, the database last, so a database file only
        # appears once its media is in place.
        if db_path.exists():
            raise RestoreError("a database appeared at the target during the restore")
        if (out / MEDIA_DIR).is_dir():
            if media_target.is_dir():
                media_target.rmdir()
            os.replace(out / MEDIA_DIR, media_target)
        os.replace(out / DB_MEMBER, db_path)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return key


def restore_on_startup(db_path: Path) -> str | None:
    """Restore into a fresh volume when `LADLE_RESTORE` is set and no database exists yet."""
    value = os.environ.get(RESTORE_ENV, "").strip()
    if not value or db_path.exists():
        return None
    return restore(store_from_env(), db_path, None if value == "latest" else value)


# --- job ---------------------------------------------------------------------------------


def _job(db_path: Path) -> None:
    backup(db_path, store_from_env())


jobs.JOBS["backup"] = _job


# --- command line ------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # exit 2 without echoing argument values
        self.print_usage(sys.stderr)
        print("usage problem: bad or missing arguments", file=sys.stderr)
        raise SystemExit(2)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog="python -m app.backup", description="Ladle backup and restore")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup", help="back up LADLE_DB_PATH to the configured store")
    sub.add_parser("list", help="list backup keys, oldest first")
    rest = sub.add_parser("restore", help="restore a backup into a new database path")
    rest.add_argument("--to", required=True, type=Path, help="database path to create")
    rest.add_argument("--key", default=None, help="exact backup key (default: newest)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        db_path = db.db_path_from_env() if args.command == "backup" else None
    except RuntimeError as exc:
        print(f"usage problem: {exc}", file=sys.stderr)
        return 2
    try:
        store = store_from_env()
        if db_path is not None:
            print(backup(db_path, store))
        elif args.command == "list":
            for key in backup_keys(store):
                print(key)
        else:
            print(restore(store, args.to, args.key))
    except BackupConfigError as exc:
        print(f"usage problem: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - report the type, never data
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
