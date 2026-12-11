"""Unit tests for B4's builder choices (tech-design 8.5).

acceptance/test_b6_bot_reads.py covers the contract; these cover what it leaves out: A1's
bot_loop alert stays open while the guard keeps refusing, source matching, a few plan and
command edge cases, and the app wires Reads into Intent.
"""

from __future__ import annotations

import inspect
import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app import __version__, alerts, clock, db, events, main
from app.bot import replies

NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def _guard_event(conn: sqlite3.Connection, at: datetime) -> None:
    with clock.frozen(at), conn:
        events.record(
            conn,
            {
                "event_id": str(uuid.uuid4()),
                "type": "bot_message",
                "device_role": "household",
                "app_version": __version__,
                "device_ts": at.isoformat(timespec="milliseconds"),
                "payload": {
                    "message_id": 1,
                    "user_role": "k",
                    "action": "loop_guard",
                    "fields_ok": False,
                    "model_ok": False,
                    "clarify_turn": 0,
                    "cost_usd": 0,
                },
            },
        )


def _open(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT kind FROM alerts WHERE cleared_at IS NULL")}


def test_bot_loop_stays_open_while_the_guard_refused_in_the_last_hour(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        with clock.frozen(NOW), conn:
            alerts.raise_alert(conn, alerts.BOT_LOOP, alerts.fixed_message(alerts.BOT_LOOP))
        _guard_event(conn, NOW)
        with clock.frozen(NOW + timedelta(minutes=15)), conn:
            alerts.evaluate(conn)
        assert "bot_loop" in _open(conn), "8.5: no clear while the guard refuses"
        with clock.frozen(NOW + timedelta(minutes=61)), conn:
            alerts.evaluate(conn)
        assert "bot_loop" not in _open(conn), "11.2: clears an hour after the last refusal"
    finally:
        conn.close()


def test_source_code_matches_code_or_label() -> None:
    assert replies.source_code(" Blinkit ") == "blinkit"
    assert replies.source_code("VEG BILL") == "photo"
    assert replies.source_code("notes") == "note"
    assert replies.source_code("Amazon") == "amazon"


def test_plan_reply_sunday_and_unplanned(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        text = replies.plan_reply(conn, date(2026, 12, 19), date(2026, 12, 20))
    finally:
        conn.close()
    assert text == "Sat 19 Dec\nLunch: not planned\nDinner: not planned\n\nSun 20 Dec: no cooking"


def test_parse_command_bot_suffix_case_and_digits() -> None:
    assert replies.parse_command("/list@ladle_bot") == ("list", "")
    assert replies.parse_command("/LIST") == ("list", "")
    assert replies.parse_command("/list2") is None


def test_app_wires_reads_into_intent() -> None:
    source = inspect.getsource(main._build_bot)
    assert "bot_replies.Reads(" in source
    assert "**reads.handlers()" in source and "commands=reads" in source
    assert "**proposals.handlers()" in source  # B3 and B4 handlers together (wave 3c)


def test_split_message_keeps_short_text_and_cuts_long_at_lines() -> None:
    assert replies.split_message("a\nb") == ["a\nb"]
    lines = [f"#{i} Sat 12 Dec Store B ₹45.00" for i in range(400)]
    parts = replies.split_message("\n".join(lines))
    assert len(parts) > 1
    assert all(len(p) <= replies.MAX_MESSAGE_CHARS for p in parts)
    assert "\n".join(parts).split("\n") == lines
    assert replies.split_message("x" * 9000, limit=4000) == ["x" * 4000, "x" * 4000, "x" * 1000]
