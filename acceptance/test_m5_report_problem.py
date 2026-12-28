"""M5 Report a problem (GitHub issue #139): M5.1 to M5.3.

Criteria (the issue's own IDs):
    M5.1  a "Report a problem" button stays under the bot chat for admins only. One tap, no
          model call, writes one `problem_report` event: release, last 5 bot actions (codes),
          last kitchen contact, open alert kinds; never message text.
    M5.2  the reply confirms it and offers the prefilled draft-issue link.
    M5.3  `client_error` carries the script line number (optional, so older pages still post).
          What the page itself sends is in acceptance/e2e/test_m5_e2e_screen_error_line.py.

Interface contract: tech-design 11.8 (`app.bot.report`: `LABEL`, `REPLY`, `is_tap`, `Reports`;
`Intent(reports=)`; `PTBClient.under_chat`; `bugs.problem_draft`), 8.5 (model-down, loop guard),
8.1 (poller), 11.7 (`bugs.stream`, `send_links`, the issue address), prd 8.1.

How it works: the household is M4's `World` (synthetic, its dish names and message texts are a
marker that must never come out). Taps go in through the real poller and `Intent`, with the
real `Reads` and `LLM`, a fake model and a fake Telegram.

Test-author choices where the contract is open (stated so a reviewer can check them):
- A reply that Telegram refuses is not "the report failed", nor is it said not to be, so
  `fields_ok` is not checked then; it is false when the event can't be stored.
- The draft's body may write a time as `2027-01-13 16:30` or `2027-01-13T16:30`, in UTC like 11.7.
- How the body says that alerts were left out is not said, only that their number is there.
- `problem_draft` is tested through a tap, since the types of its times are not said.
- A `line` that is text must be refused, as it could carry the error's text; which numbers are
  refused is not said.

Every Telegram, GitHub and model call goes to a fake; no network. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import json
import logging
import re
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest


def _load(name: str) -> ModuleType:
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"m5_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"m5_{name}"] = module
    spec.loader.exec_module(module)
    return module


M4 = _load("test_m4_bug_stream")
B6 = _load("test_b6_bot_reads")
M1 = _load("test_m1_outside_heartbeat")
app_modules_as_before = M4.app_modules_as_before  # autouse: each test loads the app afresh
make = M4.make
World, Make = Any, Callable[..., Any]
ist, NOW, MARKER = M4.ist, M4.NOW, M4.MARKER  # NOW: Thu 14 Jan 2027, 03:31 IST
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)

LABEL = "Report a problem"
REPLY = (
    "Logged. To file it, tap Draft issue, add what went wrong and submit. The issue is public,"
    " so leave out names, dishes and bills."
)

# K is the admin. Chat IDs differ from user IDs, so one can't stand in for the other.
K_USER, K_CHAT = 6_510_001, 6_520_001
W_USER, W_CHAT = 6_510_002, 6_520_002
USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)
PRIVATE = (MARKER, *(str(n) for n in (K_USER, K_CHAT, W_USER, W_CHAT)))


def _need(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"M5: cannot import {name} (tech-design 11.8): {exc!r}")


# --------------------------------------------------------------------------- the bot


@dataclass
class FakeTelegram(B6.FakeTelegram):  # type: ignore[misc, name-defined]
    links: list[tuple[int, str, list[tuple[str, str]]]] = field(default_factory=list)
    refuse: bool = False
    before_links: Callable[[], None] = lambda: None

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        self.before_links()
        self.links.append((chat_id, text, [(label, url) for label, url in links]))
        if self.refuse:
            raise RuntimeError("synthetic: Telegram did not answer")


class Bot:
    """Poller -> Intent (Reads, Reports, real LLM on a fake model) on a World's database."""

    def __init__(
        self,
        w: World,
        outcomes: list[Any] | None = None,
        *,
        with_llm: bool = True,
        month_cap_usd: float = 14.0,
    ) -> None:
        report = _need("app.bot.report")
        self.w, self.intent_mod = w, _need("app.bot.intent")
        self.env = SimpleNamespace(clock_mod=w.clock)  # for B6.direct_calls
        self.model = B6.FakeModel(outcomes)
        llm_mod = _need("app.llm")
        self.llm = (
            llm_mod.LLM(w.db_path, self.model, month_cap_usd=month_cap_usd) if with_llm else None
        )
        self.telegram = FakeTelegram()
        reads = _need("app.bot.replies").Reads(w.db_path, self.telegram, dropped=lambda: 0)
        intent = self.intent_mod.Intent(
            w.db_path,
            self.llm,
            self.telegram,
            handlers=reads.handlers(),
            commands=reads,
            reports=report.Reports(w.db_path, self.telegram),
        )
        poller = _need("app.bot.poller")
        self.poller = poller.Poller(
            w.db_path, self.telegram, poller.load_users(USERS_RAW), on_text=intent.on_text
        )
        self.next_update = 100

    def send(self, text: str, *, role: str = "k", at: datetime = NOW) -> list[str]:
        """One message through the poller; the plain texts sent back."""
        user, chat = (K_USER, K_CHAT) if role == "k" else (W_USER, W_CHAT)
        update = _need("app.bot.telegram").Update(
            update_id=self.next_update,
            user_id=user,
            chat_id=chat,
            chat_type="private",
            text=text,
            sent_at=at.astimezone(UTC),
        )
        self.next_update += 1
        before = len(self.telegram.sent())
        self.telegram.batches.append([update])
        with self.w.clock.frozen(at):
            assert asyncio.run(self.poller.poll_once(timeout=0)) == 1
        return [sent for _, sent in self.telegram.sent()[before:]]

    def tap(self, at: datetime = NOW, text: str = LABEL) -> tuple[int, str, list[tuple[str, str]]]:
        """The admin's tap; returns the one reply (chat, text, links)."""
        before = len(self.telegram.links)
        assert self.send(text, at=at) == [], "M5.2: the reply is one message, with its link"
        got = self.telegram.links[before:]
        assert len(got) == 1, f"M5.2: one reply to a tap, got {len(got)}"
        return got[0]


def reports(w: World) -> list[dict[str, Any]]:
    return _events(w, "problem_report")


def _events(w: World, etype: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = w.rows("SELECT * FROM events WHERE type = ? ORDER BY rowid", etype)
    return [row | {"payload": json.loads(row["payload"])} for row in rows]


def _bot_did(w: World, at: datetime, action: str, role: str = "k") -> None:
    w.event(
        "bot_message",
        at,
        {
            "message_id": 1,
            "user_role": role,
            "action": action,
            "fields_ok": True,
            "model_ok": True,
            "clarify_turn": 0,
            "cost_usd": 0.001,
            "rules_refused": False,
        },
    )


def _alert(w: World, at: datetime, kind: str, *, clear: bool = False) -> None:
    with w.clock.frozen(at), w.conn() as conn, conn:
        if clear:
            assert w.alerts.clear_alert(conn, kind) is True
        else:
            assert w.alerts.raise_alert(conn, kind, MARKER) is True


def _busy_household(w: World, mp: pytest.MonkeyPatch) -> None:
    """More of everything than a report holds."""
    mp.setenv("FLY_IMAGE_REF", "registry.fly.io/ladle-test:deployment-01ABC")
    actions = "show_plan swap_meal add_note show_spend model_unavailable told_cook skip_day"
    for n, action in enumerate(actions.split()):
        _bot_did(w, NOW - 3 * HOUR + n * MINUTE, action, role="kw"[n % 2])
    # The newest contact by the server's clock; the screen's own clock may be days off.
    w.beat(ist(13, 22, 0), ist(10, 9))
    w.beat(ist(13, 21, 30), ist(20, 9))
    _alert(w, NOW - 5 * HOUR, "login_needed:synthetic-a")
    _alert(w, NOW - 4 * HOUR, "cost_50")
    _alert(w, NOW - 3 * HOUR, "job_failed:daily_check")
    _alert(w, NOW - 2 * HOUR, "cost_50", clear=True)
    _alert(w, NOW - HOUR, "kitchen_offline")


LAST_FIVE = ["skip_day", "told_cook", "model_unavailable", "show_spend", "add_note"]
OPEN = ["login_needed:synthetic-a", "job_failed:daily_check", "kitchen_offline"]


# =========================================================================== M5.1 one tap


def test_M5_1_one_tap_writes_one_report_of_codes_times_and_the_release(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    _busy_household(w, monkeypatch)
    bot = Bot(w)
    runs, calls = (w.rows(f"SELECT COUNT(*) AS n FROM {t}") for t in ("runs", "llm_calls"))  # noqa: S608
    stored_before_reply: list[int] = []
    bot.telegram.before_links = lambda: stored_before_reply.append(len(reports(w)))
    bot.tap()

    (event,) = reports(w)
    assert event["device_role"] == "household"
    assert M4._parse(event["server_ts"]) == NOW
    payload = dict(event["payload"])
    assert M4._parse(payload.pop("kitchen_seen_at")) == ist(13, 22, 0)
    assert payload == {
        "release": "deployment-01ABC",
        "last_actions": LAST_FIVE,
        "open_alerts": OPEN,
    }
    assert stored_before_reply == [1], "11.8: the event is committed before the reply is sent"

    assert w.rows("SELECT COUNT(*) AS n FROM runs") == runs, "11.8: a tap starts no run"
    assert w.rows("SELECT COUNT(*) AS n FROM llm_calls") == calls
    assert bot.model.messages.created == [], "M5.1: no model call"

    done = _events(w, "bot_message")[-1]["payload"]
    assert (done["action"], done["user_role"]) == ("report_problem", "k")
    assert (done["model_ok"], done["fields_ok"]) == (False, True)
    assert (done["clarify_turn"], done["cost_usd"]) == (0, 0)
    row = w.rows("SELECT * FROM bot_messages ORDER BY id DESC LIMIT 1")[0]
    assert (row["role"], row["text"]) == ("k", LABEL), "8.1: the poller stores its row as ever"
    assert done["message_id"] == row["id"]

    # A second tap is a second report, and knows about the first.
    bot.tap(NOW + MINUTE)
    assert len(reports(w)) == 2
    assert reports(w)[1]["payload"]["last_actions"] == ["report_problem", *LAST_FIVE[:4]]


def test_M5_1_a_first_day_with_nothing_yet_can_be_reported(make: Make) -> None:
    w = make()
    w.sql("DELETE FROM events")
    _, _, ((_, url),) = Bot(w).tap()
    assert reports(w)[0]["payload"] == {
        "release": "local",
        "last_actions": [],
        "kitchen_seen_at": None,
        "open_alerts": [],
    }
    assert M4._fields(url)["title"].startswith("Problem reported ")


def test_M5_1_an_odd_release_is_cleaned_and_cut(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    monkeypatch.setenv("FLY_IMAGE_REF", "registry.fly.io/ladle-test:v1.2_a-b +\u00e9@" + "z" * 70)
    Bot(w).tap()
    want = ("v1.2_a-b____" + "z" * 70)[:64]
    assert reports(w)[0]["payload"]["release"] == want


def test_M5_1_no_text_name_or_id_is_in_the_report_the_link_or_the_log(
    make: Make, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    w = make()
    _busy_household(w, monkeypatch)  # dish names and alert messages are the marker
    caplog.set_level(logging.DEBUG)
    bot = Bot(w, with_llm=False)
    bot.send(f"please swap {MARKER}", at=NOW - MINUTE)
    reply = bot.tap()
    assert reports(w)[0]["payload"]["last_actions"][0] == "model_unavailable"
    said = json.dumps(reports(w)) + json.dumps(reply[1:]) + caplog.text
    for private in PRIVATE:
        assert private not in said


def test_M5_1_only_the_label_from_an_admin_is_a_tap(make: Make) -> None:
    make()
    report, poller = _need("app.bot.report"), _need("app.bot.poller")
    assert report.LABEL == LABEL
    users = {u.role: u for u in poller.load_users(USERS_RAW).values()}

    def is_tap(text: str, role: str = "k") -> bool:
        incoming = poller.Incoming(
            update_id=1,
            bot_message_id=1,
            user=users[role],
            text=text,
            truncated=False,
            sent_at=NOW.astimezone(UTC),
        )
        return bool(report.is_tap(incoming))

    assert is_tap(LABEL) and is_tap("  report A PROBLEM\n")
    for text in ("", "report", f"{LABEL} with lunch", f"/{LABEL}", f"{LABEL}."):
        assert not is_tap(text), f"M5.1: {text!r} is an ordinary message"
    assert not is_tap(LABEL, "w"), "M5.1: admins only"


def test_M5_1_the_same_words_from_the_other_user_are_an_ordinary_message(make: Make) -> None:
    w = make()
    bot = Bot(w, [B6.choose("help")])
    assert bot.send(LABEL, role="w") == [bot.intent_mod.CAPABILITIES]
    assert len(bot.model.messages.created) == 1, "8.2: the model reads it"
    assert reports(w) == [] and bot.telegram.links == []
    assert _events(w, "bot_message")[-1]["payload"]["action"] == "help"


@pytest.mark.parametrize("down", ["no_model", "month_cap", "loop_guard"])
def test_M5_1_works_with_the_model_down_and_leaves_that_state_alone(make: Make, down: str) -> None:
    w = make()
    bot = Bot(w, with_llm=down != "no_model", month_cap_usd=0.001 if down == "month_cap" else 14.0)
    if down == "loop_guard":
        B6.direct_calls(bot, NOW - 10 * MINUTE, 50)
    made = len(bot.model.messages.created)
    model_down = bot.intent_mod.MODEL_DOWN

    bot.tap(NOW)
    assert bot.send("swap lunch", at=NOW + MINUTE) == [model_down], "8.5: the tap told nobody"
    bot.tap(NOW + 2 * MINUTE)
    assert bot.send("swap lunch", at=NOW + 3 * MINUTE) == [], "8.5: still said once"
    assert len(reports(w)) == 2
    assert len(bot.model.messages.created) == made


def test_M5_1_a_tap_drops_a_pending_clarify_question(make: Make) -> None:
    w = make()
    bot = Bot(w, [B6.choose("cancel_all_meals"), B6.choose("help")])
    assert bot.send("do the thing") == [bot.intent_mod.CLARIFY]
    bot.tap(NOW + MINUTE)
    bot.send("what can you do", at=NOW + 2 * MINUTE)
    created = bot.model.messages.created
    assert len(created) == 2
    assert "earlier_turns" not in json.dumps(created[1].get("messages")), "11.8: like a command"


def test_M5_1_a_reply_that_could_not_be_sent_does_not_lose_the_report(make: Make) -> None:
    w = make()
    bot = Bot(w)
    bot.telegram.refuse = True
    bot.send(LABEL)
    assert len(bot.telegram.links) == 1, "M5.2: the reply was tried"
    assert len(reports(w)) == 1
    assert _events(w, "bot_message")[-1]["payload"]["action"] == "report_problem"


def test_M5_1_a_report_that_could_not_be_stored_is_not_called_logged(make: Make) -> None:
    w = make()
    bot = Bot(w)
    w.run_ddl(
        "CREATE TRIGGER m5_refuse BEFORE INSERT ON events WHEN NEW.type = 'problem_report'"
        " BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
    )
    said = bot.send(LABEL)
    assert reports(w) == []
    assert not any("Logged" in text for text in said) and bot.telegram.links == []
    done = _events(w, "bot_message")[-1]["payload"]
    assert (done["action"], done["fields_ok"]) == ("report_problem", False)


def test_M5_1_the_event_refuses_text_and_the_screen_cannot_send_it(make: Make) -> None:
    w = make()
    events = _need("app.events")

    def raw(**payload: Any) -> dict[str, Any]:
        good = {
            "release": "local",
            "last_actions": ["help"],
            "kitchen_seen_at": None,
            "open_alerts": ["job_failed:daily_check"],
        }
        return {
            "event_id": str(uuid.uuid4()),
            "type": "problem_report",
            "device_role": "household",
            "app_version": "0.0.0-test",
            "device_ts": NOW.isoformat(),
            "payload": good | payload,
        }

    events.validate(raw())
    sentence = "the dal was too salty today"
    for bad in (
        {"text": sentence},
        {"release": sentence},
        {"last_actions": [sentence]},
        {"open_alerts": [sentence]},
        {"kitchen_seen_at": sentence},
        {"last_actions": ["help"] * 6},
    ):
        with pytest.raises(events.EventError):
            events.validate(raw(**bad))
    assert reports(w) == []
    status, _ = _post(raw() | {"device_role": "kitchen"})
    assert status == 400, "prd 8.1: problem_report is written by the server only"


# ------------------------------------------------------------------ M5.1 the button


class Wire:
    """Answers python-telegram-bot below its HTTP library and records (method, chat, markup)."""

    def __init__(self, mp: pytest.MonkeyPatch, *, refuse_inline: bool = False) -> None:
        from telegram.request import HTTPXRequest

        self.sent: list[tuple[str, int, dict[str, Any]]] = []

        async def do_request(
            request: Any, url: str, method: str, request_data: Any = None, *a: Any, **kw: Any
        ) -> tuple[int, bytes]:
            name = url.rsplit("/", 1)[-1]
            if name == "getMe":
                me = {"id": 1, "is_bot": True, "first_name": "synthetic", "username": "x_bot"}
                return 200, json.dumps({"ok": True, "result": me}).encode()
            sent = request_data.parameters
            markup = sent.get("reply_markup") or {}
            markup = json.loads(markup) if isinstance(markup, str) else markup
            self.sent.append((name, int(sent["chat_id"]), markup))
            if refuse_inline and "inline_keyboard" in markup:
                refusal = {"ok": False, "error_code": 400, "description": "Bad Request: synthetic"}
                return 400, json.dumps(refusal).encode()
            chat = {"id": int(sent["chat_id"]), "type": "private"}
            result = {"message_id": 1, "date": 1, "chat": chat, "text": "x"}
            return 200, json.dumps({"ok": True, "result": result}).encode()

        mp.setattr(HTTPXRequest, "do_request", do_request)


def _client() -> Any:
    client = _need("app.bot.telegram").PTBClient("1:" + "synthetic")
    assert getattr(client, "under_chat", None) == {}, "M5.1: PTBClient.under_chat, empty at first"
    return client


def _is_button(markup: dict[str, Any]) -> bool:
    keys = [[k if isinstance(k, str) else k["text"] for k in r] for r in markup.get("keyboard", [])]
    if not keys:
        return False
    assert keys == [[LABEL]], "M5.1: one key"
    assert markup.get("resize_keyboard") is True and markup.get("is_persistent") is True
    assert not markup.get("one_time_keyboard"), "M5.1: the button stays"
    return True


def test_M5_1_every_plain_text_to_a_named_chat_carries_the_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Wire(monkeypatch)
    client = _client()
    asyncio.run(client.send_message(5, "before"))
    client.under_chat[5] = LABEL
    asyncio.run(client.send_message(5, "one"))
    asyncio.run(client.send_message(5, "two"))
    asyncio.run(client.send_message(6, "someone else"))
    got = [(chat, _is_button(markup)) for _, chat, markup in wire.sent]
    assert got == [(5, False), (5, True), (5, True), (6, False)]
    assert wire.sent[0][2] == wire.sent[3][2] == {}
    _client()  # another client starts with none


def test_M5_1_messages_with_their_own_buttons_keep_them(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = Wire(monkeypatch)
    client = _client()
    client.under_chat[5] = LABEL
    asyncio.run(client.send_links(5, "x", [("Draft issue", "https://github.com/x")]))
    asyncio.run(client.send_buttons(5, "x", [("Confirm", "c:1")]))
    for name, _, markup in wire.sent:
        assert name == "sendMessage"
        assert set(markup) == {"inline_keyboard"}, "11.8: their own buttons, and nothing removed"


def test_M5_1_a_link_message_telegram_refuses_goes_out_with_the_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Wire(monkeypatch, refuse_inline=True)
    client = _client()
    client.under_chat[5] = LABEL
    asyncio.run(client.send_links(5, "x", [("Draft issue", "https://github.com/x")]))
    assert len(wire.sent) == 2
    assert _is_button(wire.sent[1][2]), "11.8: also the text sent alone after a refusal"


class WiredTelegram:
    """The client `app.main` builds: gives one tap from each user, then nothing."""

    made: list[WiredTelegram] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.under_chat: dict[int, str] = {}
        self.links: list[tuple[int, str]] = []
        self.first_poll: dict[int, str] | None = None
        self.made.append(self)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        await asyncio.sleep(0.02)
        if self.first_poll is not None:
            return []
        self.first_poll = dict(self.under_chat)
        update = _need("app.bot.telegram").Update
        return [
            update(
                update_id=n,
                user_id=user,
                chat_id=chat,
                chat_type="private",
                text=LABEL,
                sent_at=datetime.now(UTC),
            )
            for n, (user, chat) in enumerate([(W_USER, W_CHAT), (K_USER, K_CHAT)], start=1)
        ]

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        self.links.append((chat_id, text))

    def __getattr__(self, name: str) -> Any:
        async def noop(*args: Any, **kwargs: Any) -> None:
            return None

        return noop


def test_M5_1_the_running_app_gives_the_button_to_admins_only_and_takes_the_tap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(WiredTelegram, "made", [])
    monkeypatch.setattr(M1, "FakeTelegram", WiredTelegram)
    monkeypatch.setattr(M1, "BOT_USERS_RAW", USERS_RAW)
    db_path = tmp_path / "ladle.db"

    def stored(etype: str) -> int:
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            sql = "SELECT COUNT(*) FROM events WHERE type = ?"
            return int(conn.execute(sql, (etype,)).fetchone()[0])

    with M1._booted(db_path, monkeypatch, bot=True, lease=True):
        deadline = time.monotonic() + 10
        while stored("bot_message") < 2:
            assert time.monotonic() < deadline, "M5.1: the running app took no message"
            time.sleep(0.05)
    polled = [c for c in WiredTelegram.made if c.first_poll is not None]
    assert len(polled) == 1
    assert polled[0].first_poll == {K_CHAT: LABEL}, "M5.1: the admin's chat, and nobody else's"
    assert polled[0].links == [(K_CHAT, REPLY)]
    assert stored("problem_report") == 1


# =========================================================================== M5.2 the reply


def test_M5_2_the_reply_confirms_and_offers_the_prefilled_issue(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make()
    _busy_household(w, monkeypatch)
    chat, text, links = Bot(w).tap()
    assert _need("app.bot.report").REPLY == REPLY
    assert (chat, text) == (K_CHAT, REPLY)
    assert [label for label, _ in links] == ["Draft issue"]

    fields = M4._fields(links[0][1])  # address, 3 fields, `bug` label, at most 1,500 characters
    assert fields["title"] == "Problem reported 2027-01-13 22:01 UTC"
    body = fields["body"]
    for part in ("deployment-01ABC", *LAST_FIVE, *OPEN):
        assert part in body, f"M5.2: the body names {part}"
    assert "swap_meal" not in body and "cost_50" not in body
    assert re.search(r"2027-01-13[T ]16:30", body), "M5.2: the last kitchen contact"
    assert re.search(r"^What went wrong:[ \t]*$", body, re.MULTILINE), "M5.2: his line, empty"
    assert w.gh.calls == [], "M5.2: the app never goes to GitHub"


def test_M5_2_alerts_that_do_not_fit_are_left_out_last_first_and_counted(make: Make) -> None:
    w = make()
    kinds = [f"login_needed:synthetic-account-{n:02}" for n in range(60)]
    for n, kind in enumerate(kinds):
        _alert(w, NOW - 2 * HOUR + n * MINUTE, kind)
    _, _, ((_, url),) = Bot(w).tap()
    assert reports(w)[0]["payload"]["open_alerts"] == kinds, "M5.1: the event has them all"

    body = M4._fields(url)["body"]  # checks the length, and that the link is whole
    shown = re.findall(r"login_needed:synthetic-account-\d\d", body)
    assert shown == kinds[: len(shown)] and 0 < len(shown) < 60
    rest = re.sub(r"synthetic-account-\d\d|\d{4}-\d\d-\d\d[T ][\d:.]+", "", body)
    assert re.search(rf"\b{60 - len(shown)}\b", rest), "M5.2: how many were left out"
    assert re.search(r"^What went wrong:[ \t]*$", body, re.MULTILINE)


# =========================================================================== M5.3 the line


def _post(event: dict[str, Any]) -> tuple[int, Any]:
    main = _need("app.main")
    from fastapi.testclient import TestClient

    main.app.dependency_overrides[main.require_kitchen] = lambda: None
    try:
        with TestClient(main.app) as client:
            response = client.post("/events", json={"events": [event]})
            return response.status_code, response.json()
    finally:
        main.app.dependency_overrides.clear()


NO_LINE = object()


@pytest.mark.parametrize(
    ("line", "stored"),
    [
        pytest.param(321, True, id="a_line"),
        pytest.param(None, True, id="null"),
        pytest.param(NO_LINE, True, id="an_older_page"),
        pytest.param(f"321: cannot read {MARKER}", False, id="text"),
        pytest.param([321], False, id="a_list"),
    ],
)
def test_M5_3_client_error_takes_an_optional_line_number(
    make: Make, line: Any, stored: bool
) -> None:
    w = make()
    payload = {"message": "TypeError", "load_ms": 120}
    if line is not NO_LINE:
        payload["line"] = line
    status, answer = _post(
        {
            "event_id": str(uuid.uuid4()),
            "type": "client_error",
            "device_role": "kitchen",
            "app_version": "0.0.0-test",
            "device_ts": "2027-01-14T03:31:00+05:30",
            "payload": payload,
        }
    )
    got = [e["payload"] for e in _events(w, "client_error")]
    if not stored:
        assert (status, got) == (400, []), "M5.3: a line is a number, never text"
        return
    assert (status, answer) == (200, {"stored": 1, "duplicates": 0})
    assert (got[0]["message"], got[0].get("line")) == (
        "TypeError",
        None if line is NO_LINE else line,
    )


def _screen(w: World, at: datetime, **line: Any) -> None:
    payload = {"message": "TypeError", "load_ms": 120} | line
    row = list(w._event("client_error", at, payload, device_ts=at - 20 * M4.DAY))
    row[3] = "kitchen"
    w._store_events([tuple(row)])


def test_M5_3_a_screen_bug_has_the_newest_line_that_was_sent(make: Make) -> None:
    w = make()
    _screen(w, ist(12, 9))
    _screen(w, ist(12, 10), line=None)
    (bug,) = w.stream()
    assert (bug.line, bug.count) == (0, 2), "11.7: 0 when no event has one"
    _screen(w, ist(13, 11), line=88)
    _screen(w, ist(13, 10), line=50)  # stored later, sent earlier
    _screen(w, ist(13, 12), line=None)
    _screen(w, ist(13, 13))
    (bug,) = w.stream()
    assert (bug.line, bug.count) == (88, 6)
    assert bug.key == M4.screen_key("TypeError"), "11.7: the line is not in the key"


def test_M5_3_the_draft_issue_of_a_screen_bug_names_its_line(make: Make) -> None:
    w = make()
    w.store_reading(M4.reading())
    _screen(w, NOW - HOUR, line=8317)
    (draft,), _ = M4._links(w, NOW)
    assert re.search(r"\b8317\b", M4._fields(draft.url)["body"])
