"""Unit tests for the dry-run kit's check rules (app/dryrun.py, tech-design 6.11).

The acceptance tests (acceptance/test_d*.py) run the CLI end to end; these pin the rules
changed in review: D2 matches changes per kind, D5 checks the month total against the cap,
D6 refuses without the switch, and the kitchen page shows DRY RUN whenever the switch is on.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import clock, db, dryrun, events, llm

AT = datetime(2031, 3, 10, 10, 0, tzinfo=clock.IST)
SINCE = AT - timedelta(hours=2)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = sqlite3.connect(path)
    yield c
    c.close()


def _event(conn: sqlite3.Connection, etype: str, payload: dict[str, object]) -> None:
    raw = {
        "event_id": str(uuid.uuid4()),
        "type": etype,
        "device_role": "household",
        "app_version": "0.0.0-test",
        "device_ts": AT.isoformat(),
        "payload": payload,
    }
    with clock.frozen(AT), conn:
        assert events.record(conn, raw)


def _proposal(conn: sqlite3.Connection, action: str, outcome: str) -> None:
    stamp = AT.astimezone(UTC).isoformat(timespec="milliseconds")
    with conn:
        conn.execute(
            "INSERT INTO proposals (id, role, chat_ref, action, fields, created_at, expires_at,"
            " outcome, decided_at) VALUES (?, 'k', 'k', ?, '{}', ?, ?, ?, ?)",
            (uuid.uuid4().hex, action, stamp, stamp, outcome, stamp),
        )


def _lines(report: dryrun.Report) -> dict[str, bool]:
    return {text: ok for ok, text in report.lines}


def test_d2_a_change_is_matched_only_by_a_proposal_of_its_kind(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOT_USERS", raising=False)
    # A swap with no confirmed swap_meal, beside a confirmed told_cook proposal: the counts
    # match (1 and 1), but the kinds don't.
    _event(
        conn,
        "meal_swapped",
        {
            "date": "2031-03-11",
            "slot": "lunch",
            "from_dish": 1,
            "to_dish": 2,
            "offered_rank": 1,
            "via": "bot",
        },
    )
    _proposal(conn, "told_cook", "confirmed")
    report = dryrun.Report()
    dryrun.check_d2(conn, SINCE.astimezone(UTC), report)
    confirm_line = next(ok for ok, text in report.lines if "no change without Confirm" in text)
    assert confirm_line is False


def _call(conn: sqlite3.Connection, cost: float, ok: bool, error: str | None, at: datetime) -> None:
    stamp = at.astimezone(UTC).isoformat(timespec="milliseconds")
    with conn:
        run = conn.execute(
            "INSERT INTO runs (kind, started_at, ended_at, cap_usd, spent_usd, outcome)"
            " VALUES ('test', ?, ?, 20, ?, NULL)",
            (stamp, stamp, cost),
        ).lastrowid
        conn.execute(
            "INSERT INTO llm_calls (run_id, purpose, model, prompt_name, prompt_sha256,"
            " cost_usd, est_cost_usd, ok, error, created_at)"
            " VALUES (?, 'bot_intent', 'm', 'p', 's', ?, ?, ?, ?, ?)",
            (run, cost, cost, 1 if ok else 0, error, stamp),
        )


def _cap_lines(conn: sqlite3.Connection) -> dict[str, bool]:
    report = dryrun.Report()
    dryrun.check_d5(conn, SINCE.astimezone(UTC), report)
    return {t: ok for ok, t in report.lines if "cap" in t and "months" in t}


def test_d5_a_small_call_after_a_refusal_is_fine_while_the_month_stays_under_the_cap(
    conn: sqlite3.Connection,
) -> None:
    _call(conn, llm.MONTH_CAP_USD - 0.05, True, None, AT)
    _call(conn, 0.0, False, "cap_month", AT + timedelta(hours=1))
    _call(conn, 0.01, True, None, AT + timedelta(hours=2))
    assert all(_cap_lines(conn).values())


def test_d5_ok_calls_past_the_month_cap_fail(conn: sqlite3.Connection) -> None:
    _call(conn, llm.MONTH_CAP_USD - 0.05, True, None, AT)
    _call(conn, 0.0, False, "cap_month", AT + timedelta(hours=1))
    _call(conn, 0.10, True, None, AT + timedelta(hours=2))
    assert not any(_cap_lines(conn).values())


def test_d6_refuses_without_the_switch_and_never_reads_a_store(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(clock.DRY_RUN_ENV, raising=False)

    def boom(_key: str | None) -> tuple[bool, list[str]]:
        raise AssertionError("restore_check ran with the switch off")

    monkeypatch.setattr(dryrun, "restore_check", boom)
    report = dryrun.Report()
    dryrun.check_d6(conn, SINCE.astimezone(UTC), report)
    assert not report.ok and len(report.lines) == 1


def test_kitchen_page_shows_dry_run_when_the_switch_is_on_at_offset_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from app import main

    secret = "unit-kitchen-secret-" + "a" * 32
    monkeypatch.setenv("LADLE_DB_PATH", str(tmp_path / "ladle.db"))
    monkeypatch.setenv("KITCHEN_SECRET", secret)
    monkeypatch.setenv(clock.DRY_RUN_ENV, "1")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BOT_USERS", raising=False)
    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        client.get(f"/k/{secret}")
        html = client.get("/kitchen").text
    assert '<meta name="ladle-dry-run" content="1">' in html
    assert '<meta name="ladle-clock-offset" content="0">' in html


def test_status_spend_leaves_out_preload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sitting's $3 cap is read from `status`: real calls count, the preload doesn't."""
    path = tmp_path / "ladle.db"
    db.migrate(path)
    monkeypatch.setenv("LADLE_DB_PATH", str(path))
    monkeypatch.setenv("LADLE_DRY_RUN", "1")
    assert dryrun.main(["preload-spend", "5"]) == 0
    stamp = "2031-03-01T00:00:00.000+00:00"
    c = sqlite3.connect(path)
    with c:
        run_id = c.execute(
            "INSERT INTO runs (kind, started_at, cap_usd, spent_usd) VALUES ('test', ?, 1, 0.25)",
            (stamp,),
        ).lastrowid
        c.execute(
            "INSERT INTO llm_calls (run_id, purpose, model, prompt_name, prompt_sha256,"
            " cost_usd, est_cost_usd, ok, created_at)"
            " VALUES (?, 'bot_intent', 'm', 'p', 'x', 0.25, 0.25, 1, ?)",
            (run_id, stamp),
        )
    c.close()
    capsys.readouterr()
    assert dryrun.main(["status"]) == 0
    assert "model spend 0.2500 USD" in capsys.readouterr().out


def test_status_month_spend_counts_preload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`month spend` is what the cap sees in the fake month, so it includes the preload."""
    path = tmp_path / "ladle.db"
    db.migrate(path)
    monkeypatch.setenv("LADLE_DB_PATH", str(path))
    monkeypatch.setenv("LADLE_DRY_RUN", "1")
    assert dryrun.main(["preload-spend", "5"]) == 0
    capsys.readouterr()
    assert dryrun.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "model spend 0.0000 USD" in out
    assert "month spend 5.0000 USD" in out


def test_d3_excuses_a_rule_4_break_only_when_the_plan_dropped_rule_4_by_its_expiry() -> None:
    from datetime import date

    from app import rules

    mon, wed, fri = date(2031, 3, 10), date(2031, 3, 12), date(2031, 3, 14)
    unused = rules.Violation(4, "perishable_unused", item="leaf")
    owed = {"leaf": wed}
    # Dropped on Wednesday, the leaf's expiry: excused (prd 5.3 step 5).
    assert dryrun.d3_breaks([unused], set(), {wed}, owed) == []
    # Dropped only after it expired, or never: still a break.
    assert dryrun.d3_breaks([unused], set(), {fri}, owed) == [unused]
    assert dryrun.d3_breaks([unused], set(), set(), owed) == [unused]
    # A slot-level break is excused only in its own relaxed slot.
    gap = rules.Violation(3, "repeat_gap", mon, "lunch", 0, 7)
    assert dryrun.d3_breaks([gap], {("2031-03-10", "lunch")}, set(), owed) == []
    assert dryrun.d3_breaks([gap], {("2031-03-10", "dinner")}, {mon}, owed) == [gap]
