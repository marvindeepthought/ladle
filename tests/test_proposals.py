"""Builder unit tests for B3 beyond the acceptance tests: the real Telegram client's buttons and
edits (with a fake python-telegram-bot), send failures, the expiry loop, the late flag, spec
registration and the startup wiring. No network: Telegram is a fake."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import clock, db
from app.bot import proposals as bot_proposals
from app.bot import telegram as bot_telegram
from app.bot.actions import Choice
from app.bot.poller import BotUser, Incoming
from app.bot.proposals import LATE, LIFETIME, Proposals, ProposalSpec

NOW = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)  # Tue 15 Dec, 10:00 IST
K = BotUser(user_id=1, chat_id=11, role="k", admin=True, told_cook=False)
W = BotUser(user_id=2, chat_id=22, role="w", admin=False, told_cook=True)
USERS = {1: K, 2: W}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


class FakeTelegram:
    def __init__(self, *, fail_send: bool = False, fail_edit: bool = False) -> None:
        self.sent: list[tuple[int, str]] = []
        self.buttons: list[tuple[int, str, list[tuple[str, str]]]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.fail_send = fail_send
        self.fail_edit = fail_edit

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        if self.fail_send:
            raise ConnectionError("synthetic")
        self.sent.append((chat_id, text))

    async def answer_callback(self, callback_id: str) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def send_buttons(self, chat_id: int, text: str, buttons: Any) -> int:
        self.buttons.append((chat_id, text, list(buttons)))
        return 100 + len(self.buttons)

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        if self.fail_edit:
            raise ConnectionError("synthetic")
        self.edits.append((chat_id, message_id, text))


def incoming(sent_at: datetime | None = NOW) -> Incoming:
    return Incoming(1, 1, K, "skip tomorrow", False, sent_at)


def events_of(path: Path, type_: str) -> list[dict[str, Any]]:
    with sqlite3.connect(path) as conn:
        rows = conn.execute(
            "SELECT payload, device_role FROM events WHERE type = ? ORDER BY rowid", (type_,)
        ).fetchall()
    return [{**json.loads(p), "_role": r} for p, r in rows]


def last_id(path: Path) -> str:
    with sqlite3.connect(path) as conn:
        return str(conn.execute("SELECT id FROM proposals ORDER BY rowid DESC").fetchone()[0])


def skip(day: date = date(2026, 12, 16)) -> Choice:
    return Choice("skip_day", {"date": day})


# --------------------------------------------------------------------------- the real client


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def initialize(self) -> None:
        return None

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(("send_message", kwargs))
        return type("M", (), {"message_id": 77})()

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.calls.append(("edit_message_text", kwargs))


def test_ptb_client_sends_one_row_of_buttons_and_edits_without_them() -> None:
    client = bot_telegram.PTBClient("1:" + "a" * 10)
    fake = FakeBot()
    client._bot = fake  # type: ignore[assignment]
    mid = asyncio.run(client.send_buttons(5, "Skip?", [("Confirm", "c:ab"), ("Cancel", "x:ab")]))
    assert mid == 77
    kwargs = fake.calls[0][1]
    markup = kwargs["reply_markup"]
    assert [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard] == [
        [("Confirm", "c:ab"), ("Cancel", "x:ab")]
    ]
    assert "parse_mode" not in kwargs
    asyncio.run(client.edit_message(5, 77, "Skipped."))
    name, kwargs = fake.calls[1]
    assert name == "edit_message_text" and "reply_markup" not in kwargs
    assert kwargs == {"text": "Skipped.", "chat_id": 5, "message_id": 77}


def test_callback_data_fits_telegram_limit() -> None:
    from telegram.constants import InlineKeyboardButtonLimit

    data = "c:" + "a" * 22
    assert len(data.encode()) <= InlineKeyboardButtonLimit.MAX_CALLBACK_DATA


# --------------------------------------------------------------------------- framework


def test_registering_an_action_twice_is_refused(db_path: Path) -> None:
    props = Proposals(db_path, FakeTelegram(), USERS)
    with pytest.raises(ValueError):
        props.register(bot_proposals.B3_SPECS[0])
    # B8's skip_meal and unskip_meal (8.8) and B9's notes (8.9) come with the default specs.
    assert set(props.handlers()) == {
        "skip_day",
        "unskip_day",
        "set_meal_status",
        "skip_meal",
        "unskip_meal",
        "add_note",
        "cancel_note",
    }


def test_a_later_issue_adds_its_action_by_registering_a_spec(db_path: Path) -> None:
    applied: list[tuple[dict[str, Any], str]] = []
    with pytest.raises(ValueError):
        Proposals(db_path, FakeTelegram(), USERS).register(
            ProposalSpec("show_plan", "day", lambda c, f: None, lambda c, f: ("", ""), print)
        )
    spec = ProposalSpec(
        "plan_now",
        "day",
        lambda conn, f: None,
        lambda conn, f: ("Plan now?", "Planned."),
        lambda conn, f, role: applied.append((dict(f), role)),
    )
    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS, specs=(spec,))
    with clock.frozen(NOW):
        asyncio.run(
            props.handlers()["plan_now"](incoming(), Choice("plan_now", {"date": NOW.date()}))
        )
        asyncio.run(props.on_callback(K, f"c:{last_id(db_path)}"))
    assert applied == [({"date": NOW.date()}, "k")]
    assert tg.edits == [(11, 101, "Planned.")]


def test_late_flag_never_reaches_apply_and_cancel_is_late_declined(db_path: Path) -> None:
    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS)
    with clock.frozen(NOW):
        asyncio.run(props.handlers()["skip_day"](incoming(NOW - timedelta(hours=3)), skip()))
        assert tg.buttons[0][1] == f"{LATE} Skip Wednesday 16 Dec?"
        asyncio.run(props.on_callback(K, f"x:{last_id(db_path)}"))
    assert [e["outcome"] for e in events_of(db_path, "bot_proposal")] == ["late_declined"]
    assert tg.edits == [(11, 101, f"Cancelled: {LATE} Skip Wednesday 16 Dec?")]


def test_no_sent_time_is_not_late(db_path: Path) -> None:
    tg = FakeTelegram()
    with clock.frozen(NOW):
        asyncio.run(Proposals(db_path, tg, USERS).handlers()["skip_day"](incoming(None), skip()))
    assert tg.buttons[0][1] == "Skip Wednesday 16 Dec?"


def test_failed_edit_and_mirror_are_logged_and_the_change_stands(
    db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS)
    with clock.frozen(NOW):
        asyncio.run(props.handlers()["skip_day"](incoming(), skip()))
        tg.fail_edit = tg.fail_send = True
        asyncio.run(props.on_callback(K, f"c:{last_id(db_path)}"))
    assert [e["outcome"] for e in events_of(db_path, "bot_proposal")] == ["confirmed"]
    assert events_of(db_path, "day_skipped") == [
        {"date": "2026-12-16", "reason": "skip", "_role": "household"}
    ]
    push = events_of(db_path, "bot_push")
    assert [(p["kind"], p["delivered"], p["user_role"]) for p in push] == [("mirror", False, "w")]
    assert "proposal edit failed: ConnectionError" in caplog.text
    assert "mirror send failed: ConnectionError" in caplog.text


def test_tap_on_a_proposal_for_an_unregistered_action_does_nothing(db_path: Path) -> None:
    tg = FakeTelegram()
    with clock.frozen(NOW):
        asyncio.run(Proposals(db_path, tg, USERS).handlers()["skip_day"](incoming(), skip()))
        pid = last_id(db_path)
        asyncio.run(Proposals(db_path, tg, USERS, specs=()).on_callback(K, f"c:{pid}"))
    assert events_of(db_path, "bot_proposal") == []


@pytest.mark.parametrize("data", [None, "", "c:", "z:" + "a" * 22, "c:" + "a" * 22 + " x", "c:a b"])
def test_malformed_callback_data_is_ignored(db_path: Path, data: str | None) -> None:
    tg = FakeTelegram()
    asyncio.run(Proposals(db_path, tg, USERS).on_callback(K, data))
    assert tg.sent == tg.edits == []


def test_run_loop_expires_and_stops(db_path: Path) -> None:
    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS)
    with clock.frozen(NOW):
        asyncio.run(props.handlers()["skip_day"](incoming(), skip()))
    with clock.frozen(NOW + LIFETIME):

        async def go() -> None:
            stop = asyncio.Event()
            task = asyncio.create_task(props.run_loop(stop, every_s=0.01))
            while not tg.edits:
                await asyncio.sleep(0.01)
            stop.set()
            await asyncio.wait_for(task, 2)

        asyncio.run(go())
    assert [(e["outcome"], e["_role"]) for e in events_of(db_path, "bot_proposal")] == [
        ("expired", "system")
    ]


def test_run_loop_survives_an_expiry_error(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    props = Proposals(db_path, FakeTelegram(), USERS)
    calls = 0

    async def boom() -> int:
        nonlocal calls
        calls += 1
        raise RuntimeError("synthetic")

    monkeypatch.setattr(props, "expire_due", boom)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(props.run_loop(stop, every_s=0.01))
        while calls < 2:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(go())
    assert "proposal expiry failed: RuntimeError" in caplog.text


# --------------------------------------------------------------------------- startup


def test_startup_wires_proposals_into_intent_and_the_poller(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from app import main
    from app.bot import poller as bot_poller

    seen: dict[str, Any] = {}

    class Recorder(bot_poller.Poller):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.update(kwargs)
            super().__init__(*args, **kwargs)

        async def run(self, stop: asyncio.Event, *, timeout: int = 50) -> None:
            await stop.wait()

    monkeypatch.setenv("LADLE_DB_PATH", str(db_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:" + "a" * 10)
    monkeypatch.setenv(
        "BOT_USERS",
        json.dumps([{"user_id": 1, "chat_id": 1, "role": "k", "admin": True, "told_cook": False}]),
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(main.bot_poller, "Poller", Recorder)
    monkeypatch.setattr(main.bot_telegram, "PTBClient", lambda token: FakeTelegram())
    with TestClient(main.app):
        pass
    callback = seen["on_callback"]
    assert isinstance(callback.__self__, Proposals)
    # B6's told-cook taps (8.7) and I3's bill buttons (6.7).
    assert set(callback.__self__.prefixes) == {"t:", "b:", "s:", "m:"}  # B5 adds s: and m: (8.6)
    from app.bot.bills import Bills

    assert isinstance(callback.__self__.prefixes["b:"].__self__, Bills)
    assert isinstance(seen["on_photo"].__self__, Bills)
    intent = seen["on_text"].__self__
    # B4's read handlers sit beside B3's in the same map (wave 3c).
    # B6's told_cook proposal joins them, and its `t:` taps are routed ahead of c:/x: (8.7).
    # I3 adds correct_bill_line; B8's skip_meal and unskip_meal come with the default specs (8.8).
    writes = {
        "skip_day",
        "unskip_day",
        "set_meal_status",
        "told_cook",
        "correct_bill_line",
        "skip_meal",
        "unskip_meal",
        # B9 (8.9): notes come with the default specs; bill actions and plan_now in app.main.
        "add_note",
        "cancel_note",
        "plan_now",
        "bill_save_anyway",
        "bill_discard",
    }
    assert writes <= set(intent.handlers)
    assert set(intent.handlers) - writes == {
        "show_plan",
        "show_shopping_list",
        "show_spend",
        "show_notes",
        "admin_summary",
        "swap_meal",  # B5 (8.6)
    }
    # swap_meal goes to the swap flow, not to proposals' generic propose handler.
    assert getattr(intent.handlers["swap_meal"], "__qualname__", "") == "Swaps.handler"


# --------------------------------------------------------------------------- review round 1


def test_confirm_after_midnight_does_not_change_a_passed_day(db_path: Path) -> None:
    """prd 5.7 rule 1 read again at Confirm: "skip today" proposed at 23:50 IST and confirmed
    at 00:05 IST the next day changes nothing."""
    tg = FakeTelegram()
    props = Proposals(db_path, tg, USERS)
    late_evening = datetime(2026, 12, 15, 18, 20, tzinfo=UTC)  # Tue 23:50 IST
    with clock.frozen(late_evening):
        asyncio.run(props.handlers()["skip_day"](incoming(late_evening), skip(date(2026, 12, 15))))
    with clock.frozen(late_evening + timedelta(minutes=15)):  # Wed 00:05 IST
        asyncio.run(props.on_callback(K, f"c:{last_id(db_path)}"))
    assert [e["outcome"] for e in events_of(db_path, "bot_proposal")] == ["stale"]
    assert events_of(db_path, "day_skipped") == []
    assert tg.sent == [(11, bot_proposals.OUT_OF_WINDOW)]
    assert tg.buttons == [tg.buttons[0]], "no re-proposal for a passed day"
    assert tg.edits == [(11, 101, "Not applied: Skip Tuesday 15 Dec?")]


def test_mirror_push_is_a_system_event(db_path: Path) -> None:
    props = Proposals(db_path, FakeTelegram(), USERS)
    with clock.frozen(NOW):
        asyncio.run(props.handlers()["skip_day"](incoming(), skip()))
        asyncio.run(props.on_callback(K, f"c:{last_id(db_path)}"))
    assert [p["_role"] for p in events_of(db_path, "bot_push")] == ["system"]


# --------------------------------------------------------------------------- review round 2


def test_late_message_about_a_passed_day_gets_no_proposal(db_path: Path) -> None:
    tg = FakeTelegram()
    sent = datetime(2026, 12, 15, 18, 25, tzinfo=UTC)  # Tue 23:55 IST
    with clock.frozen(sent + timedelta(hours=3)):  # Wed 02:55 IST
        asyncio.run(
            Proposals(db_path, tg, USERS).handlers()["skip_day"](
                incoming(sent), skip(date(2026, 12, 15))
            )
        )
    assert tg.buttons == []
    assert tg.sent == [(11, bot_proposals.OUT_OF_WINDOW)]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT count(*) FROM proposals").fetchone() == (0,)


# --------------------------------------------------------------------------- prefix routing (B6)


def test_route_sends_a_registered_prefix_to_its_handler_before_confirm(db_path: Path) -> None:
    """8.4 Callback data: a later issue's prefix (B6 `t:`) is routed before c:/x:."""
    props = Proposals(db_path, FakeTelegram(), USERS)
    got: list[str] = []

    async def handler(user: BotUser, data: str) -> None:
        got.append(data)

    props.route("t:", handler)
    user = next(iter(USERS.values()))
    asyncio.run(props.on_callback(user, "t:2026-12-15:no"))
    asyncio.run(props.on_callback(user, "c:" + "a" * 22))  # unknown id: ignored, not routed
    asyncio.run(props.on_callback(user, None))
    assert got == ["t:2026-12-15:no"]


@pytest.mark.parametrize("prefix", ["c:", "x:", "t", "tt:", "T:", ""])
def test_route_refuses_own_or_malformed_prefixes(db_path: Path, prefix: str) -> None:
    props = Proposals(db_path, FakeTelegram(), USERS)

    async def handler(user: BotUser, data: str) -> None:
        return None

    with pytest.raises(ValueError):
        props.route(prefix, handler)


def test_route_refuses_a_prefix_twice(db_path: Path) -> None:
    props = Proposals(db_path, FakeTelegram(), USERS)

    async def handler(user: BotUser, data: str) -> None:
        return None

    props.route("t:", handler)
    with pytest.raises(ValueError):
        props.route("t:", handler)


# --------------------------------------------------------------------------- B9 window fix (8.9)


def test_window_passes_an_unset_optional_date_and_fails_closed_on_a_missing_required_one() -> None:
    with clock.frozen(NOW):
        today = clock.now_ist().date()
        # add_note: the window covers only its optional date, so no date means nothing to check.
        assert bot_proposals._in_window_now("add_note", {"note_type": "other"})
        assert bot_proposals._in_window_now(
            "add_note", {"note_type": "event", "date": today + timedelta(days=7)}
        )
        assert not bot_proposals._in_window_now(
            "add_note", {"note_type": "event", "date": today + timedelta(days=8)}
        )
        # skip_day's date is required: missing or unreadable still fails closed.
        assert not bot_proposals._in_window_now("skip_day", {})
        assert not bot_proposals._in_window_now("skip_day", {"date": "2026-12-16"})
        # No window at all.
        assert bot_proposals._in_window_now("cancel_note", {"note_id": 1})
