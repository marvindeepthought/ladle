"""Unit tests for the error store (M2, tech-design 11.4) that need its internals."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app import clock, db, errors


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
