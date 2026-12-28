"""F1 app skeleton (GitHub issue #10, specs/issues.md F1).

Criterion F1: FastAPI app boots in pytest on a temp DB; migrations apply twice
idempotently; /healthz 200; `fly deploy` of the empty app answers /healthz.

No interface contract came with the issue, so these tests use the smallest one the specs
imply (tech-design 1, 2, 3, 8, 11) and the test author states it here:

    app/main.py   exposes `app`, a `fastapi.FastAPI` instance (tech-design 2).
    LADLE_DB_PATH environment variable: path of the SQLite database file. The app reads
                  it at import or at startup; the tests set it before importing `app.main`
                  and import a fresh copy for every boot.
    Startup       (the lifespan run by `TestClient(app)` as a context manager) opens that
                  file and applies every pending migration from `migrations/`
                  (`001_init.sql` ..., tech-design 2), so a fresh volume works (A4).
                  Migrations are forward-only (tech-design 11); applying them again to an
                  up-to-date database changes nothing. Each start does record itself:
                  one new row in `boots` (tech-design 11.4).
    GET /healthz  no auth; 200 on the empty app (tech-design 8).
    fly.toml      at the repo root: region `sin` (tech-design 3); one machine that never
                  auto-stops and deploys with strategy `immediate` (tech-design 1); a volume
                  mount holding LADLE_DB_PATH; a Fly health check on /healthz.

The live `fly deploy` needs a Fly token and the network, so it is Kirushanth's step
(`needs-you`) and is not run here; `test_F1_fly_deploy_config_checks_healthz` checks only
the config that deploy reads. Everything runs in-process on a temp DB; no network.
"""

from __future__ import annotations

import importlib
import sqlite3
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "migrations"
FLY_TOML = REPO_ROOT / "fly.toml"
DB_ENV = "LADLE_DB_PATH"


def _fresh_app_module(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Import a fresh `app.main` with LADLE_DB_PATH pointing at `db_path`."""
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        return importlib.import_module("app.main")
    except ImportError as exc:  # the skeleton does not exist yet
        pytest.fail(f"F1: cannot import app.main (the FastAPI app): {exc!r}")


def _test_client(app: Any) -> Any:
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except ImportError as exc:
        pytest.fail(f"F1: FastAPI (with its test client) is not installed: {exc!r}")
    assert isinstance(app, FastAPI), f"F1: app.main.app is not a FastAPI app: {type(app)!r}"
    return TestClient(app)


def _boot(db_path: Path, monkeypatch: pytest.MonkeyPatch, run: Any = None) -> Any:
    """Boot the app on `db_path` (startup and shutdown run); return `run(client)`."""
    module = _fresh_app_module(db_path, monkeypatch)
    app = getattr(module, "app", None)
    assert app is not None, "F1: app.main has no `app`"
    with _test_client(app) as client:
        return run(client) if run is not None else None


def _schema(db_path: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()


def _user_version(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _table_rows(db_path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, sorted, so a re-applied migration shows up as a change."""
    out: dict[str, list[tuple[Any, ...]]] = {}
    with sqlite3.connect(db_path) as conn:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()  # noqa: S608
            out[table] = sorted(rows, key=repr)
    return out


def test_F1_app_boots_on_temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app starts in pytest against a database file in a temp dir, and uses only it."""
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db_path = tmp_path / "data" / "ladle.db"
    db_path.parent.mkdir()

    _boot(db_path, monkeypatch)

    assert db_path.is_file(), f"F1: booting did not create the database at {DB_ENV}"
    with sqlite3.connect(db_path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    assert integrity == "ok", f"F1: temp database fails integrity_check: {integrity}"
    assert _schema(db_path), "F1: no migrations were applied to the temp database at startup"
    stray = [p.name for p in workdir.rglob("*") if p.is_file()]
    assert not stray, f"F1: booting wrote files outside {DB_ENV}: {stray}"


def test_F1_migrations_apply_twice_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Booting twice on one database applies migrations once; the second run changes nothing."""
    sql_files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
    assert sql_files, "F1: no numbered migrations in migrations/ (tech-design 2: 001_init.sql)"

    db_path = tmp_path / "ladle.db"
    _boot(db_path, monkeypatch)
    schema_1 = _schema(db_path)
    version_1 = _user_version(db_path)
    assert schema_1, "F1: the first boot applied no migrations"

    # Data written between runs must survive the second apply (forward-only, never reset).
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE f1_sentinel (v TEXT NOT NULL)")
        conn.execute("INSERT INTO f1_sentinel (v) VALUES ('kept')")
    rows_1 = _table_rows(db_path)

    _boot(db_path, monkeypatch)  # must not raise on an up-to-date database
    schema_2 = [r for r in _schema(db_path) if r[1] != "f1_sentinel"]
    rows_2 = _table_rows(db_path)

    assert schema_2 == schema_1, "F1: the second migration run changed the schema"
    assert _user_version(db_path) == version_1, "F1: the second run changed PRAGMA user_version"
    # The start itself, not a migration, adds one row to `boots` (tech-design 11.4). Only that
    # one new row is allowed: the earlier rows stay as they were, like every other table.
    boots_1, boots_2 = rows_1.pop("boots"), rows_2.pop("boots")
    assert [r for r in boots_2 if r in boots_1] == boots_1, "F1: the second run changed `boots`"
    assert len(boots_2) == len(boots_1) + 1, "F1: the second start must add one `boots` row"
    assert rows_2 == rows_1, (
        "F1: the second migration run changed stored rows (re-recorded or reset): "
        f"{sorted(t for t in set(rows_1) | set(rows_2) if rows_1.get(t) != rows_2.get(t))}"
    )


def test_F1_healthz_200(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /healthz on the empty app answers 200 with no auth, cookie or header."""
    db_path = tmp_path / "ladle.db"

    def run(client: Any) -> Any:
        client.cookies.clear()
        return client.get("/healthz")

    response = _boot(db_path, monkeypatch, run)
    assert response.status_code == 200, f"F1: /healthz answered {response.status_code}"
    assert str(db_path) not in response.text, "F1: /healthz body leaks the database path"


def _find_healthz_checks(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("path") == "/healthz":
            found.append(node)
        for value in node.values():
            found.extend(_find_healthz_checks(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_find_healthz_checks(value))
    return found


def _as_list(node: Any) -> list[Any]:
    if node is None:
        return []
    return node if isinstance(node, list) else [node]


def test_F1_fly_deploy_config_checks_healthz() -> None:
    """The config `fly deploy` reads makes Fly check /healthz on one always-on machine.

    The live deploy itself is Kirushanth's `needs-you` step (Fly token, network).
    """
    assert FLY_TOML.is_file(), "F1: no fly.toml at the repo root, so `fly deploy` has no config"
    config = tomllib.loads(FLY_TOML.read_text(encoding="utf-8"))

    assert config.get("primary_region") == "sin", "F1: primary_region must be sin (tech-design 3)"

    checks = _find_healthz_checks(config)
    assert checks, "F1: fly.toml has no health check on /healthz"

    services = _as_list(config.get("http_service")) + _as_list(config.get("services"))
    assert services, "F1: fly.toml declares no http_service or services, so nothing answers"
    for service in services:
        assert service.get("auto_stop_machines") in (False, "off"), (
            "F1: auto_stop_machines must be off; nothing inbound wakes the poller (tech-design 1)"
        )

    strategy = (config.get("deploy") or {}).get("strategy")
    assert strategy == "immediate", "F1: deploy strategy must be immediate (tech-design 1)"

    mounts = _as_list(config.get("mounts"))
    assert mounts, "F1: fly.toml mounts no volume, so the SQLite file would not survive"
    destinations = [str(m.get("destination", "")).rstrip("/") for m in mounts]
    db_env = (config.get("env") or {}).get(DB_ENV)
    assert db_env, f"F1: fly.toml [env] does not set {DB_ENV}"
    assert any(d and str(db_env).startswith(d + "/") for d in destinations), (
        f"F1: {DB_ENV} is not on the mounted volume ({destinations})"
    )
