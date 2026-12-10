"""Unit tests for app/backup.py (issue A3) beyond the A4 acceptance tests."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app import backup, clock

IST = timezone(timedelta(hours=5, minutes=30))


class FakePaginator:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs

    def paginate(self, Bucket: str) -> list[dict[str, Any]]:  # noqa: N803
        keys = sorted(self.blobs)
        # Three pages, the last empty, as S3 pagination can return.
        first, rest = keys[:1], keys[1:]
        return [
            {"Contents": [{"Key": k} for k in first]},
            {"Contents": [{"Key": k} for k in rest]},
            {},
        ]


class FakeS3:
    """Records calls the way boto3's S3 client takes them."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.buckets: set[str] = set()

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        self.buckets.add(bucket)
        self.blobs[key] = Path(filename).read_bytes()

    def download_file(self, bucket: str, key: str, filename: str) -> None:
        self.buckets.add(bucket)
        Path(filename).write_bytes(self.blobs[key])

    def get_paginator(self, name: str) -> FakePaginator:
        assert name == "list_objects_v2"
        return FakePaginator(self.blobs)

    def delete_object(self, Bucket: str, Key: str) -> None:  # noqa: N803
        self.buckets.add(Bucket)
        del self.blobs[Key]


def _db(path: Path) -> Path:
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (1)")
    return path


def test_bucket_store_round_trip_through_backup_and_restore(tmp_path: Path) -> None:
    s3 = FakeS3()
    store = backup.BucketStore("b", s3)
    db = _db(tmp_path / "ladle.db")
    with clock.frozen(datetime(2026, 12, 12, 3, 0, tzinfo=IST)):
        key = backup.backup(db, store)
    assert key == "ladle-2026-12-12.tar.gz"
    s3.blobs["other.txt"] = b"x"
    assert store.keys() == ["ladle-2026-12-12.tar.gz", "other.txt"]
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert backup.restore(store, fresh / "ladle.db") == key
    assert (fresh / "ladle.db").is_file()
    store.delete("other.txt")
    assert s3.buckets == {"b"}


def test_bucket_settings_without_boto3_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in backup.BUCKET_ENV:
        monkeypatch.setenv(name, "fake-" + name.lower())
    monkeypatch.delenv(backup.DIR_ENV, raising=False)
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(backup.BackupConfigError) as err:
        backup.store_from_env()
    assert "fake-" not in str(err.value)


def test_dir_store_refuses_path_keys_and_hides_temp_files(tmp_path: Path) -> None:
    store = backup.DirStore(tmp_path)
    src = tmp_path / "src"
    src.write_bytes(b"x")
    for bad in ("../x", "a/b", ".hidden", ""):
        with pytest.raises(ValueError):
            store.put(bad, src)
    (tmp_path / ".ladle-2026-12-12.tar.gz.abc.part").write_bytes(b"partial")
    assert store.keys() == ["src"]


def test_dir_store_needs_an_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(backup.BackupConfigError):
        backup.DirStore(tmp_path / "missing")


def test_invalid_calendar_dates_are_not_backups_and_never_pruned(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    store = backup.DirStore(tmp_path / "s")
    (tmp_path / "s" / "ladle-2020-02-30.tar.gz").write_bytes(b"x")
    assert backup.backup_keys(store) == []
    db = _db(tmp_path / "ladle.db")
    with clock.frozen(datetime(2026, 12, 12, 3, 0, tzinfo=IST)):
        backup.backup(db, store)
    assert "ladle-2020-02-30.tar.gz" in store.keys()


def test_restore_on_startup_ignores_unset_and_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(backup.RESTORE_ENV, raising=False)
    assert backup.restore_on_startup(tmp_path / "ladle.db") is None
    monkeypatch.setenv(backup.RESTORE_ENV, "latest")
    existing = _db(tmp_path / "ladle.db")
    assert backup.restore_on_startup(existing) is None


def test_backup_of_missing_database_raises_and_uploads_nothing(tmp_path: Path) -> None:
    store = backup.DirStore(tmp_path)
    with pytest.raises(FileNotFoundError):
        backup.backup(tmp_path / "nope.db", store)
    assert store.keys() == []
    assert not (tmp_path / "nope.db").exists()


def test_cli_failure_prints_type_not_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(backup.DIR_ENV, str(tmp_path))
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "nope.db"))
    assert backup.main(["backup"]) == 1
    err = capsys.readouterr().err
    assert "FileNotFoundError" in err


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_restore_refuses_leftover_wal_or_journal(tmp_path: Path, suffix: str) -> None:
    """A WAL left by a deleted database would be replayed onto the restored file."""
    (tmp_path / "s").mkdir()
    store = backup.DirStore(tmp_path / "s")
    with clock.frozen(datetime(2026, 12, 12, 3, 0, tzinfo=IST)):
        backup.backup(_db(tmp_path / "src.db"), store)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / f"ladle.db{suffix}").write_bytes(b"old")
    with pytest.raises(backup.RestoreError):
        backup.restore(store, fresh / "ladle.db")
    assert sorted(p.name for p in fresh.iterdir()) == [f"ladle.db{suffix}"]


def test_restore_handles_odd_characters_in_the_path(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    store = backup.DirStore(tmp_path / "s")
    with clock.frozen(datetime(2026, 12, 12, 3, 0, tzinfo=IST)):
        backup.backup(_db(tmp_path / "src.db"), store)
    fresh = tmp_path / "a ?#% dir"
    fresh.mkdir()
    backup.restore(store, fresh / "ladle.db")
    assert (fresh / "ladle.db").is_file()


def test_replayed_backup_never_touches_the_real_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A far-future replay of `backup` must not prune real backups (round-2 review)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "replay_under_test", Path(__file__).resolve().parents[1] / "scripts" / "replay.py"
    )
    assert spec is not None and spec.loader is not None
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)

    real = tmp_path / "real"
    real.mkdir()
    keys = ["ladle-2026-12-08.tar.gz", "ladle-2026-12-09.tar.gz", "ladle-2026-12-10.tar.gz"]
    for key in keys:
        (real / key).write_bytes(b"real backup")
    monkeypatch.setenv(backup.DIR_ENV, str(real))
    data = tmp_path / "data"
    data.mkdir()
    out = tmp_path / "copy.db"
    code = replay.main(
        [
            "--clock",
            "2027-03-01T03:00:00+05:30",
            "--data",
            str(data),
            "--job",
            "backup",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    assert sorted(p.name for p in real.iterdir()) == keys
    assert os.environ[backup.DIR_ENV] == str(real)
    made = list(tmp_path.glob("copy-backups-*/*"))
    assert [p.name for p in made] == ["ladle-2027-03-01.tar.gz"]
