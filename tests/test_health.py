"""Unit tests for M3's builder choices (tech-design 11.6).

acceptance/test_m3_daily_checks.py covers the contract; these cover the runbook staying complete,
the pieces shared with the alerts, and edges the contract leaves to the builder.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import alerts, backup, clock, db, errors, health, scheduler

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2027, 1, 14, 3, 31, tzinfo=IST)
RUNBOOK = Path(__file__).resolve().parents[1] / "specs" / "health-runbook.md"


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "ladle.db"
    db.migrate(target)
    monkeypatch.setattr(health, "_memory_min", None)
    monkeypatch.setattr(health, "DATES", {})
    monkeypatch.setattr(backup, "last_bytes", None)
    return target


@pytest.fixture
def conn(path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(path)
    yield connection
    connection.close()


def _codes(path: Path, now: datetime = NOW) -> list[str]:
    return [f.code for f in health.evaluate(path, now, now - health.DAY)]


def _slot(conn: sqlite3.Connection, job: str, at: datetime, outcome: str = "ok") -> None:
    stamp = scheduler._stamp(at)
    conn.execute(
        "INSERT INTO job_slots (job, slot_at, claimed_at, ended_at, outcome)"
        " VALUES (?, ?, ?, ?, ?)",
        (job, stamp, stamp, stamp, outcome),
    )


def test_runbook_and_code_name_the_same_things() -> None:
    rows = set(re.findall(r"^\| `([a-z0-9_]+)` \|", RUNBOOK.read_text(encoding="utf-8"), re.M))
    new_alerts = {
        alerts.KITCHEN_NEVER,
        alerts.KITCHEN_FAILING,
        alerts.BOT_FAILING,
        alerts.NO_BACKUP,
    }
    assert rows == {*health.CODES, *new_alerts, *health.DATES}


def test_every_scheduled_job_has_words() -> None:
    assert set(health._JOB_WORDS) == {entry.job for entry in scheduler.SCHEDULE}


def test_an_empty_database_has_no_finding(path: Path) -> None:
    assert _codes(path) == []


def test_the_quarter_hour_still_running_is_not_a_gap(path: Path, conn: sqlite3.Connection) -> None:
    for hour, minute in ((3, 0), (3, 15)):
        _slot(conn, "alerts", datetime(2027, 1, 14, hour, minute, tzinfo=IST))
    assert "app_down" not in _codes(path, NOW)  # 03:30 is due and not claimed yet
    assert "app_down" in _codes(path, NOW + timedelta(minutes=15))


def _question(conn: sqlite3.Connection, day: int) -> None:
    at = datetime(2027, 1, day, 20, 0, 30, tzinfo=IST).astimezone(clock.UTC)
    stamp = at.isoformat(timespec="milliseconds")
    conn.execute(
        "INSERT INTO runs (kind, started_at, ended_at, cap_usd, outcome)"
        " VALUES ('told_cook_question', ?, ?, 0, 'sent')",
        (stamp, stamp),
    )


def test_old_unanswered_questions_are_not_repeated_after_a_break(
    path: Path, conn: sqlite3.Connection
) -> None:
    for day in (4, 5, 6):
        _question(conn, day)
    conn.executemany(
        "INSERT INTO days (date, skipped_reason) VALUES (?, 'away')",
        [(f"2027-01-{d:02d}",) for d in range(7, 14)],
    )
    assert "answers_none" in _codes(path, datetime(2027, 1, 7, 3, 31, tzinfo=IST))
    assert "answers_none" not in _codes(path, NOW)


def _stored_backup(conn: sqlite3.Connection, day: int, size: int) -> None:
    conn.execute(
        "INSERT INTO health_days (date, verdict, findings, vitals, created_at)"
        " VALUES (?, 'ok', '[]', ?, ?)",
        (f"2027-01-{day:02d}", json.dumps({"backup_bytes": size}), "2027-01-01T00:00:00+00:00"),
    )


def test_a_small_backup_is_still_seen_once_its_row_is_stored(
    path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_backup(conn, 13, 1000)
    _stored_backup(conn, 14, 400)
    monkeypatch.setattr(backup, "last_bytes", 400)  # the same backup, still in memory
    assert "backup_small" in _codes(path)


def test_a_failed_upload_leaves_the_last_size(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def keys(self) -> list[str]:
            return []

        def put(self, key: str, source: Path) -> None:
            raise OSError

    monkeypatch.setattr(backup, "last_bytes", 7)
    with pytest.raises(OSError):
        backup.backup(path, Broken())  # type: ignore[arg-type]
    assert backup.last_bytes == 7


def test_burst_counts_across_areas_and_only_in_a_row(path: Path, conn: sqlite3.Connection) -> None:
    errors._buffer.clear()
    for area, minutes in (("route:/a", 20), ("route:/ab", 10), ("route:/a", 1), ("other", 1)):
        with clock.frozen(NOW - timedelta(minutes=minutes)):
            errors.capture(ValueError(), area)
    assert errors.flush(path) == 4

    def most(within: int, lookback: int) -> int:
        return errors.burst(
            conn,
            NOW,
            ("route:/a",),
            within=timedelta(minutes=within),
            lookback=timedelta(minutes=lookback),
        )

    assert [most(15, 30), most(20, 30), most(20, 15), most(5, 0)] == [2, 3, 2, 0]


def test_after_alerts_never_raises(tmp_path: Path) -> None:
    with clock.frozen(NOW):
        health.after_alerts(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()


def test_dropped_lines_are_counted_once_and_empty_headings_go(path: Path) -> None:
    found = [
        health.Finding("disk", "disk_full", health.ACTION, health.FAULT, {"pct": 91.0}),
        health.Finding("bills", "bill_missed", health.RECOVERED, None, {}),
    ]
    assert health._finding_lines(found, 2)[2] == "Recovered:"
    assert health._finding_lines(found, 1)[2:] == ["- and 1 more"]


def test_the_week_reports_a_small_backup_from_a_weekday(
    path: Path, conn: sqlite3.Connection
) -> None:
    for day, size in ((8, 1000), (9, 1000), (10, 300), (11, 301), (12, 302), (13, 303)):
        _stored_backup(conn, day, size)

    def small(since: timedelta) -> bool:
        return "backup_small" in {f.code for f in health.evaluate(path, NOW, NOW - since)}

    assert small(health.WEEK)
    assert not small(health.DAY)
    assert "backup_small" not in {
        f.code
        for f in health.evaluate(path, NOW + health.WEEK, NOW)  # reported the week it happened
    }


def test_one_low_memory_reading_marks_one_day(
    path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for free, at in ((9, NOW + timedelta(seconds=20)), (90, NOW + health.DAY)):
        monkeypatch.setattr(health, "read_memory", lambda free=free: (free, 224))
        with clock.frozen(at):
            health.after_alerts(path)
    rows = conn.execute("SELECT findings LIKE '%memory_low%' FROM health_days ORDER BY date")
    assert [bool(low) for (low,) in rows] == [True, False]


def test_a_broken_kitchen_check_does_not_hide_an_open_alert(
    path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(ctx: health.Context) -> list[health.Finding]:
        raise ValueError

    monkeypatch.setattr(health, "_kitchen", broken)
    monkeypatch.setitem(health.CHECKS, "kitchen", broken)
    alerts.raise_alert(conn, alerts.NO_PLAN, "Synthetic")
    assert _codes(path) == ["check_failed", "alert_open"]


def test_an_unreadable_crash_count_is_no_crash_loop(
    tmp_path: Path, path: Path, conn: sqlite3.Connection
) -> None:
    assert not health.crash_loop(tmp_path / "missing.db", NOW)
    for _ in range(health.CRASH_LOOP):
        conn.execute(
            "INSERT INTO boots (started_at, release, after_crash) VALUES (?, 'x', 1)",
            (NOW.astimezone(UTC).isoformat(timespec="milliseconds"),),
        )
    conn.commit()
    assert health.crash_loop(path, NOW), "a crash at the due time itself counts"
    assert not health.crash_loop(path, NOW + timedelta(seconds=1))


def test_github_parts_that_cannot_be_read_say_so(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> str:
        raise RuntimeError

    monkeypatch.setenv("FLY_APP_NAME", "test")
    monkeypatch.setattr(health, "_stored", broken)
    assert "github_unread" in _codes(path)
    assert "GitHub not read." in health.weekly_section(path, NOW, NOW)

    monkeypatch.undo()
    monkeypatch.setitem(
        health.CHECKS,
        "use",
        lambda ctx: [health.Finding("use", "bill_missed", "recovered", None, {})],
    )
    monkeypatch.setattr(health, "_open_bugs", broken)
    assert "0 regressions, GitHub not read." in health.weekly_section(path, NOW, NOW)


def test_a_github_read_that_raises_does_not_cost_the_row(
    path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(now: datetime) -> None:
        raise RuntimeError

    monkeypatch.setenv("FLY_APP_NAME", "test")
    monkeypatch.setattr(health, "_read_github", broken)
    assert health._run_day(path, NOW)
    vitals = json.loads(conn.execute("SELECT vitals FROM health_days").fetchone()[0])
    assert (vitals["github"], vitals["github_error"]) == (None, "error")
    assert vitals["disk_pct"] is not None
