"""Unit tests for app/db.py: the migration runner (F1). Temp files only, no network."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from app import db


def _write(directory: Path, name: str, sql: str) -> None:
    (directory / name).write_text(sql, encoding="utf-8")


@pytest.fixture
def mig_dir(tmp_path: Path) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    _write(d, "001_init.sql", "CREATE TABLE a (x INTEGER);")
    _write(d, "002_more.sql", "CREATE TABLE b (y TEXT);\nINSERT INTO b (y) VALUES ('seed');")
    return d


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def _tables(c: sqlite3.Connection) -> set[str]:
    rows = c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows}


def test_repo_migrations_load_in_order() -> None:
    migrations = db.load_migrations()
    assert migrations, "migrations/ has no files"
    assert migrations[0].name == "001_init.sql"
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))


def test_connect_uses_wal_and_foreign_keys(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_apply_runs_each_once(conn: sqlite3.Connection, mig_dir: Path) -> None:
    migrations = db.load_migrations(mig_dir)
    assert db.apply_migrations(conn, migrations) == ["001_init.sql", "002_more.sql"]
    assert db.apply_migrations(conn, migrations) == []
    assert conn.execute("SELECT COUNT(*) FROM b").fetchone()[0] == 1
    assert {"a", "b", "schema_migrations"} <= _tables(conn)
    assert sorted(db.applied_migrations(conn)) == [1, 2]


def test_new_migration_applies_on_top(conn: sqlite3.Connection, mig_dir: Path) -> None:
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    _write(mig_dir, "003_c.sql", "CREATE TABLE c (z INTEGER);")
    assert db.apply_migrations(conn, db.load_migrations(mig_dir)) == ["003_c.sql"]
    assert "c" in _tables(conn)


def test_edited_applied_migration_stops_startup(conn: sqlite3.Connection, mig_dir: Path) -> None:
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    _write(mig_dir, "001_init.sql", "CREATE TABLE a (x INTEGER, extra TEXT);")
    with pytest.raises(db.MigrationError, match="forward-only"):
        db.apply_migrations(conn, db.load_migrations(mig_dir))


def test_unknown_applied_migration_stops_startup(conn: sqlite3.Connection, mig_dir: Path) -> None:
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    (mig_dir / "002_more.sql").unlink()
    with pytest.raises(db.MigrationError, match="does not know"):
        db.apply_migrations(conn, db.load_migrations(mig_dir))


def test_failed_migration_leaves_nothing_behind(conn: sqlite3.Connection, mig_dir: Path) -> None:
    _write(mig_dir, "003_bad.sql", "CREATE TABLE half (q INTEGER);\nTHIS IS NOT SQL;")
    with pytest.raises(db.MigrationError, match="003_bad.sql failed"):
        db.apply_migrations(conn, db.load_migrations(mig_dir))
    assert not conn.in_transaction
    assert "half" not in _tables(conn)
    # The good ones before it stay applied; the bad one is not recorded.
    assert sorted(db.applied_migrations(conn)) == [1, 2]


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["001_a.sql", "003_c.sql"], "expected 002"),
        (["001_a.sql", "001_b.sql"], "expected 002"),
        (["002_a.sql"], "expected 001"),
        (["1_a.sql"], "001_name.sql"),
        (["001_Bad-Name.sql"], "001_name.sql"),
    ],
)
def test_load_refuses_bad_numbering(tmp_path: Path, names: list[str], message: str) -> None:
    for name in names:
        _write(tmp_path, name, "SELECT 1;")
    with pytest.raises(db.MigrationError, match=message):
        db.load_migrations(tmp_path)


def test_db_path_from_env_requires_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(db.DB_ENV, raising=False)
    with pytest.raises(RuntimeError, match=db.DB_ENV):
        db.db_path_from_env()
    monkeypatch.setenv(db.DB_ENV, "   ")
    with pytest.raises(RuntimeError, match=db.DB_ENV):
        db.db_path_from_env()


def test_connect_refuses_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="does not exist"):
        db.connect(tmp_path / "nope" / "ladle.db")
    assert not (tmp_path / "nope").exists()


@pytest.mark.parametrize(
    "sql",
    [
        "BEGIN;\nCREATE TABLE c (z INTEGER);\nCOMMIT;",
        "CREATE TABLE c (z INTEGER);\ncommit;",
        "CREATE TABLE c (z INTEGER);\n-- note\n  ROLLBACK;",
        "/* lead */ BEGIN IMMEDIATE;\nCREATE TABLE c (z INTEGER);",
        "CREATE TABLE c (z INTEGER); END TRANSACTION;",
        "SAVEPOINT s;\nCREATE TABLE c (z INTEGER);\nRELEASE s;",
    ],
)
def test_load_refuses_transaction_control(mig_dir: Path, sql: str) -> None:
    _write(mig_dir, "003_c.sql", sql)
    with pytest.raises(db.MigrationError, match="003_c.sql contains"):
        db.load_migrations(mig_dir)


def test_load_allows_trigger_bodies_and_keywords_in_text(
    conn: sqlite3.Connection, mig_dir: Path
) -> None:
    _write(
        mig_dir,
        "003_c.sql",
        "-- a comment that says COMMIT is fine\n"
        "CREATE TABLE c (z INTEGER, note TEXT);\n"
        "CREATE TRIGGER c_note AFTER INSERT ON c BEGIN\n"
        "    UPDATE c SET note = 'commit; rollback' WHERE rowid = NEW.rowid;\n"
        "END;\n"
        "INSERT INTO c (z) VALUES (1);",
    )
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    assert conn.execute("SELECT note FROM c").fetchone()[0] == "commit; rollback"


def test_commit_inside_a_migration_never_reaches_the_db(
    conn: sqlite3.Connection, mig_dir: Path
) -> None:
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    _write(mig_dir, "003_c.sql", "CREATE TABLE half (q INTEGER);\nCOMMIT;\nNOT SQL;")
    with pytest.raises(db.MigrationError, match="COMMIT"):
        db.apply_migrations(conn, db.load_migrations(mig_dir))
    assert "half" not in _tables(conn)


def test_load_refuses_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(db.MigrationError, match="does not exist"):
        db.load_migrations(tmp_path / "nope")


def test_load_refuses_empty_directory(tmp_path: Path) -> None:
    with pytest.raises(db.MigrationError, match="no migrations found"):
        db.load_migrations(tmp_path)


def test_migrate_fails_when_the_image_has_no_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "migrations"
    empty.mkdir()
    monkeypatch.setattr(db, "MIGRATIONS_DIR", empty)
    with pytest.raises(db.MigrationError, match="no migrations found"):
        db.migrate(tmp_path / "ladle.db")


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE c (z INTEGER);\n/* oops\n",
        "CREATE TABLE c (z INTEGER);\nINSERT INTO c (z) VALUES ('open",
        "CREATE TABLE c (z INTEGER);\nCREATE TRIGGER t AFTER INSERT ON c BEGIN\n  SELECT 1;\n",
    ],
)
def test_load_refuses_an_incomplete_last_statement(mig_dir: Path, sql: str) -> None:
    _write(mig_dir, "003_c.sql", sql)
    with pytest.raises(db.MigrationError, match="003_c.sql ends inside"):
        db.load_migrations(mig_dir)


def test_load_allows_trailing_comments_and_no_final_semicolon(mig_dir: Path) -> None:
    _write(mig_dir, "003_c.sql", "CREATE TABLE c (z INTEGER) -- no semicolon, line comment")
    _write(mig_dir, "004_d.sql", "CREATE TABLE d (z INTEGER);\n/* closed */\n")
    assert [m.name for m in db.load_migrations(mig_dir)][-2:] == ["003_c.sql", "004_d.sql"]


def test_open_transaction_after_script_rolls_back_and_stops(
    conn: sqlite3.Connection, mig_dir: Path
) -> None:
    # Bypasses load_migrations' check, so the runner's own guard is what is tested.
    db.apply_migrations(conn, db.load_migrations(mig_dir))
    bad = db.Migration(3, "003_c.sql", "CREATE TABLE half (q INTEGER);\n/* oops\n")
    with pytest.raises(db.MigrationError, match="003_c.sql left its transaction open"):
        db.apply_migrations(conn, [*db.load_migrations(mig_dir), bad])
    assert not conn.in_transaction
    assert "half" not in _tables(conn)
    assert sorted(db.applied_migrations(conn)) == [1, 2]
