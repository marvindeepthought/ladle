"""Builder's unit tests for the told-cook question (B6, tech-design 8.7): the edges the
acceptance tests leave open. Telegram is a fake; IDs are small invented numbers."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app import clock, db
from app.bot import told_cook
from app.bot.poller import BotUser
from tests.test_proposals import FakeTelegram

K = BotUser(user_id=1, chat_id=11, role="k", admin=True, told_cook=True)
W = BotUser(user_id=2, chat_id=22, role="w", admin=False, told_cook=True)
USERS = {1: K, 2: W}
FRI_2030 = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)  # Fri 18 Dec 20:30 IST


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


def answers(path: Path) -> list[tuple[str, str | None]]:
    with sqlite3.connect(path) as conn:
        return [(str(d), a) for d, a in conn.execute("SELECT date, told_cook FROM days")]


def test_due_refuses_a_naive_time() -> None:
    with pytest.raises(ValueError):
        told_cook.due(datetime(2026, 12, 18, 20, 30))


def test_a_tap_after_a_restart_still_records_but_edits_nothing(db_path: Path) -> None:
    """8.7 step 3: message ids are in memory; a new ToldCook (a restart) has none."""
    tg = FakeTelegram()
    with clock.frozen(FRI_2030):
        asyncio.run(told_cook.ToldCook(db_path, tg, USERS).ask_due())
        fresh = told_cook.ToldCook(db_path, tg, USERS)
        assert asyncio.run(fresh.on_callback(W, "t:2026-12-18:no")) is True
    assert answers(db_path) == [("2026-12-18", "no")]
    assert tg.edits == []


def test_a_failed_edit_is_logged_by_type_and_the_answer_kept(
    db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tg = FakeTelegram(fail_edit=True)
    told = told_cook.ToldCook(db_path, tg, USERS)
    with clock.frozen(FRI_2030), caplog.at_level(logging.WARNING):
        asyncio.run(told.ask_due())
        asyncio.run(told.on_callback(K, "t:2026-12-18:yes"))
    assert answers(db_path) == [("2026-12-18", "yes")]
    assert "told-cook edit failed: ConnectionError" in caplog.text


@pytest.mark.parametrize("data", ["t:", "t:2026-13-40:no", "t:2026-12-18:maybe", "t:x"])
def test_bad_t_data_is_claimed_and_ignored(db_path: Path, data: str) -> None:
    tg = FakeTelegram()
    with clock.frozen(FRI_2030):
        assert asyncio.run(told_cook.ToldCook(db_path, tg, USERS).on_callback(K, data)) is True
    assert answers(db_path) == [] and tg.sent == [] and tg.edits == []


def test_other_data_is_not_claimed(db_path: Path) -> None:
    with clock.frozen(FRI_2030):
        told = told_cook.ToldCook(db_path, FakeTelegram(), USERS)
        assert asyncio.run(told.on_callback(K, "c:" + "a" * 22)) is False
        assert asyncio.run(told.on_callback(K, None)) is False


def test_apply_is_a_no_op_when_the_answer_already_matches(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        with clock.frozen(FRI_2030), conn:
            told_cook.record_answer(conn, date(2026, 12, 18), "no", None, "button")
            told_cook.SPEC.apply(conn, {"date": date(2026, 12, 18), "answer": "no"}, "k")
        (n,) = conn.execute(
            "SELECT count(*) FROM events WHERE type = 'told_cook_answered'"
        ).fetchone()
    finally:
        conn.close()
    assert n == 1


def test_run_loop_logs_a_failed_check_by_type(
    db_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    told = told_cook.ToldCook(db_path, FakeTelegram(), USERS)

    async def boom() -> int:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(told, "ask_due", boom)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(told.run_loop(stop, every_s=0.01))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    assert "told-cook check failed: RuntimeError" in caplog.text


def test_main_style_wiring_routes_taps_and_keeps_confirm(db_path: Path) -> None:
    """As app.main builds it (8.7 Callback routing): `Proposals.route("t:", told.on_callback)`;
    a real `t:` tap reaches ToldCook and a `c:` tap still reaches Confirm."""
    from app.bot.proposals import Proposals

    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS)
    props.register(told_cook.SPEC)
    told = told_cook.ToldCook(db_path, tg, USERS)
    props.route(told_cook.PREFIX, told.on_callback)
    with clock.frozen(FRI_2030):
        asyncio.run(told.ask_due())
        asyncio.run(props.on_callback(K, "t:2026-12-18:yes"))
        proposal = asyncio.run(
            props.propose(W, "told_cook", {"date": date(2026, 12, 18), "answer": "no"})
        )
        assert proposal is not None
        asyncio.run(props.on_callback(W, f"c:{proposal}"))
    assert answers(db_path) == [("2026-12-18", "no")]
    with sqlite3.connect(db_path) as conn:
        vias = [
            r[0]
            for r in conn.execute(
                "SELECT json_extract(payload, '$.via') FROM events "
                "WHERE type = 'told_cook_answered' ORDER BY rowid"
            )
        ]
    assert vias == ["button", "typed"]
    assert ("Answered: Yes (in the other chat).") in [e[2] for e in tg.edits]
