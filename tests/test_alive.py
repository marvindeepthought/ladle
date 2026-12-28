"""/alive (M1, tech-design 11.5): the parts acceptance leaves open."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import alerts, alive, clock, db
from app.bot.poller import Poller
from app.main import app

NOW = datetime(2027, 1, 6, 6, 30, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    conn = db.connect(path)
    yield conn
    conn.close()


def _slot(conn: sqlite3.Connection, ended: datetime, job: str = "alerts") -> None:
    at = ended.isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO job_slots (job, slot_at, claimed_at, ended_at, outcome) "
        "VALUES (?, ?, ?, ?, 'ok')",
        (job, at, at, at),
    )


def _failing(conn: sqlite3.Connection, telegram: timedelta, started: timedelta) -> list[str]:
    return alive.failing(conn, NOW, started_at=NOW - started, telegram_at=NOW - telegram)


def test_exact_limits_still_hold(conn: sqlite3.Connection) -> None:
    _slot(conn, NOW - alive.ALERT_JOB_WITHIN)
    with clock.frozen(NOW - alive.UNSENT_FOR):
        alerts.raise_alert(conn, alerts.NO_PLAN, "x")
    assert _failing(conn, alive.TELEGRAM_WITHIN, timedelta(days=1)) == []
    assert _failing(conn, timedelta(hours=1), alive.START_GRACE) == []


def test_another_jobs_slot_does_not_count(conn: sqlite3.Connection) -> None:
    _slot(conn, NOW, job="backup")
    assert _failing(conn, timedelta(0), timedelta(days=1)) == ["alert_job"]


def test_reached_at_is_kept_when_a_later_poll_fails(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)

    class Client:
        fail = False

        async def get_updates(self, offset: int | None, timeout: int) -> list[object]:
            if self.fail:
                raise OSError
            return []

    client = Client()
    poller = Poller(path, client, {})  # type: ignore[arg-type]
    assert poller.reached_at is None
    with clock.frozen(NOW):
        asyncio.run(poller.poll_once(0))
    client.fail = True
    with clock.frozen(NOW + timedelta(minutes=1)), pytest.raises(OSError):
        asyncio.run(poller.poll_once(0))
    assert poller.reached_at == NOW


def test_an_unexpected_failure_says_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(db.DB_ENV, str(tmp_path / "ladle.db"))

    def broken(*args: object, **kwargs: object) -> list[str]:
        raise ValueError("private")

    monkeypatch.setattr(alive, "failing", broken)
    with TestClient(app) as client:
        response = client.get("/alive")
        assert (response.status_code, response.text) == (503, "down")
        assert "check_failed: ValueError" in caplog.text and "private" not in caplog.text
        assert client.post("/alive").status_code == 405
