"""SQLite connection and the forward-only migration runner (issue F1, tech-design 2 and 11).

The database file is named by the LADLE_DB_PATH environment variable (on Fly it sits on the
mounted volume, `fly.toml`). Migrations are the numbered files in `migrations/`
(`001_init.sql`, `002_...sql`); each is applied once, in order, in its own transaction, and
recorded in `schema_migrations` with the SHA-256 of its text. Running them again on an
up-to-date database changes nothing. An applied file whose text has changed, or a database
that has a migration this code does not know, stops startup: migrations are forward-only,
so the fix is a new migration or a restore from backup (tech-design 11), never an edit.

A migration file must not contain its own BEGIN, COMMIT or ROLLBACK: the runner wraps each
file in one transaction with its record row, so a failure leaves nothing half applied.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

DB_ENV = "LADLE_DB_PATH"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

_MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

_BOOKKEEPING = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL,
    sha256     TEXT    NOT NULL,
    applied_at TEXT    NOT NULL
)
"""


class MigrationError(RuntimeError):
    """The migrations on disk and the ones recorded in the database disagree."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def db_path_from_env() -> Path:
    """The database path from LADLE_DB_PATH; refuses to guess when it is unset."""
    value = os.environ.get(DB_ENV, "").strip()
    if not value:
        raise RuntimeError(f"{DB_ENV} is not set; it must name the SQLite database file")
    return Path(value)


def connect(path: Path) -> sqlite3.Connection:
    """Open the database in WAL mode with foreign keys on.

    `isolation_level=None` leaves transactions to the caller (explicit BEGIN and COMMIT), so
    the sqlite3 module never opens or commits one behind our back.
    """
    if not path.parent.is_dir():
        raise RuntimeError(f"the directory for {DB_ENV} does not exist: {path.parent}")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Every numbered migration in `directory`, sorted; refuses gaps, duplicates and odd names."""
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if match is None:
            raise MigrationError(f"migration file name must look like 001_name.sql: {path.name}")
        sql = path.read_text(encoding="utf-8")
        migrations.append(Migration(int(match.group(1)), path.name, sql))
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            raise MigrationError(
                f"migrations must be numbered 001, 002, ... with no gap or duplicate; "
                f"expected {expected:03d}, found {migration.name}"
            )
    return migrations


def applied_migrations(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    """Recorded migrations: version -> (name, sha256)."""
    rows = conn.execute("SELECT version, name, sha256 FROM schema_migrations").fetchall()
    return {int(v): (str(n), str(h)) for v, n, h in rows}


def apply_migrations(
    conn: sqlite3.Connection, migrations: list[Migration] | None = None
) -> list[str]:
    """Apply every pending migration in order; return the names applied (empty if none)."""
    if migrations is None:
        migrations = load_migrations()
    conn.execute(_BOOKKEEPING)
    applied = applied_migrations(conn)

    known = {m.version for m in migrations}
    unknown = sorted(v for v in applied if v not in known)
    if unknown:
        raise MigrationError(
            f"the database has migrations this code does not know: {unknown}; "
            "deploy the newer code or restore a backup"
        )

    done: list[str] = []
    for migration in migrations:
        recorded = applied.get(migration.version)
        if recorded is not None:
            name, sha = recorded
            if name != migration.name or sha != migration.sha256:
                raise MigrationError(
                    f"applied migration {name} has changed on disk ({migration.name}); "
                    "migrations are forward-only: add a new one instead"
                )
            continue
        _apply_one(conn, migration)
        done.append(migration.name)
    return done


def _apply_one(conn: sqlite3.Connection, migration: Migration) -> None:
    """Run one migration and record it in a single transaction (all or nothing).

    The script runs through `executescript`, which takes no parameters, so the record row is
    built from values this module controls: the version is an int, the name matched
    `_MIGRATION_NAME`, the hash is hex and the time is ISO 8601.
    """
    applied_at = datetime.now(UTC).isoformat(timespec="seconds")
    record = (
        "INSERT INTO schema_migrations (version, name, sha256, applied_at) "  # noqa: S608
        f"VALUES ({migration.version}, '{migration.name}', '{migration.sha256}', '{applied_at}');"
    )
    script = f"BEGIN IMMEDIATE;\n{migration.sql}\n;\n{record}\nCOMMIT;\n"
    try:
        conn.executescript(script)
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise MigrationError(f"migration {migration.name} failed: {exc}") from exc


def migrate(path: Path) -> list[str]:
    """Open the database at `path`, apply pending migrations, close it."""
    conn = connect(path)
    try:
        return apply_migrations(conn)
    finally:
        conn.close()
