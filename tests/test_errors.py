"""Unit tests for the error store (M2, tech-design 11.4) that need its internals."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import clock, db, errors, main


@pytest.fixture
def path(tmp_path: Path) -> Iterator[Path]:
    errors._buffer.clear()
    target = tmp_path / "ladle.db"
    db.migrate(target)
    yield target
    errors._buffer.clear()


def _areas(path: Path) -> list[str]:
    conn = db.connect(path)
    try:
        return [str(r[0]) for r in conn.execute("SELECT area FROM error_signatures ORDER BY area")]
    finally:
        conn.close()


def test_error_before_a_route_matches_is_route_unknown(path: Path) -> None:
    async def broken(scope: object, receive: object, send: object) -> None:
        raise ValueError("private text")

    async def go() -> None:
        with pytest.raises(ValueError):
            await errors.RouteErrors(broken)({"type": "http"}, None, None)  # type: ignore[arg-type]

    asyncio.run(go())
    assert errors.flush(path) == 1
    assert _areas(path) == ["route:unknown"]


def test_a_log_line_outside_an_except_block_is_ignored(path: Path) -> None:
    handler = errors._Handler()
    handler.emit(logging.makeLogRecord({"name": "app.x", "levelno": logging.WARNING}))
    assert errors.flush(path) == 0


def test_run_loop_prunes_when_the_day_changes(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [datetime(2027, 1, 4, 23, 59, tzinfo=UTC)]
    monkeypatch.setattr(clock, "now", lambda: now[0])
    pruned: list[Path] = []
    monkeypatch.setattr(errors, "prune", pruned.append)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(errors.run_loop(path, stop, every_s=0.01))
        await asyncio.sleep(0.1)
        assert pruned == []
        now[0] = datetime(2027, 1, 5, 0, 1, tzinfo=UTC)
        await asyncio.sleep(0.2)
        stop.set()
        await task

    asyncio.run(go())
    assert pruned == [path]


def test_app_warnings_still_reach_stderr_after_install() -> None:
    # In a subprocess: pytest's own log handlers would hide a silenced logger.
    code = (
        "import logging\n"
        "from app import errors\n"
        "errors.install()\n"
        "log = logging.getLogger('app.x')\n"
        "log.info('quiet')\n"
        "log.warning('outside')\n"
        "try:\n"
        "    raise ValueError('private text')\n"
        "except ValueError:\n"
        "    log.warning('inside')\n"
        "logging.basicConfig(format='root %(message)s')\n"
        "log.warning('once')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert done.stderr.splitlines() == ["outside", "inside", "root once"]


def test_the_app_starts_when_the_start_cannot_be_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors._buffer.clear()
    target = tmp_path / "ladle.db"
    monkeypatch.setenv("LADLE_DB_PATH", str(target))

    def locked(db_path: Path) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(errors, "start_boot", locked)
    monkeypatch.setattr(errors, "prune", locked)
    with TestClient(main.app) as client:
        assert client.get("/healthz", headers={"X-Ladle-Probe": "fly"}).status_code == 200
    assert "app.main" in _areas(target)


def test_the_app_starts_when_the_prune_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors._buffer.clear()
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "ladle.db"))

    def locked(db_path: Path) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(errors, "prune", locked)
    with TestClient(main.app) as client:
        assert client.get("/healthz", headers={"X-Ladle-Probe": "fly"}).status_code == 200


def test_the_last_flush_runs_when_the_stop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors._buffer.clear()
    target = tmp_path / "ladle.db"
    monkeypatch.setenv("LADLE_DB_PATH", str(target))

    async def broken(tasks: object) -> None:
        errors.capture(ValueError("private text"), "app.stop")
        raise RuntimeError("stop failed")

    monkeypatch.setattr(main, "_stop_tasks", broken)
    with pytest.raises(RuntimeError), TestClient(main.app):
        pass
    assert "app.stop" in _areas(target)
