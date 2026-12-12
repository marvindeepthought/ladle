"""B2 Intent: choose_action (GitHub issue #26, specs/issues.md B2).

Criteria (prd 12, tech-design 16.4):
    B5   a mocked model result with an action outside 5.7, an extra field or a date outside the
         window -> rejected, logged, one clarifying question (G5).
    B10  a mocked model reply with no tool call, or stopped at max_tokens -> the unclear state,
         no change (G5).
    G6   "swap Thu and skip Fri" -> swap proposed, then "And skip Friday too?" asked.
    G7   a 5,000-character message -> cut to 1,000 characters with a note, one model call
         (B1 tested the cut and the note; B2 owns the one model call).

Interface contract: specs/tech-design.md 8.2 (with 7.1 for `LLM`, 8.1 for the poller, 4 for the
tables, 6.1 for the clock). These tests use only the names it lists:
`app.bot.intent`: `Intent` (`on_text`), `TOOL`, `CLARIFY`, `CLARIFY_DATE`, `CLARIFY_REF`,
`CAPABILITIES`, `NOT_YET`, `ONE_AT_A_TIME`; `app.bot.actions`: `ACTIONS`, `validate`,
`Rejected`, `day_phrase`; plus `app.llm.LLM`, `app.bot.poller.Poller` / `load_users`,
`app.bot.telegram.Update`, `app.clock.frozen`, and the `events`, `llm_calls`, `runs` and
`bot_messages` tables.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Messages go in through B1's `Poller` with `on_text=Intent(...).on_text`, as in production,
  so each one has a real `bot_messages` row and G7 is tested end to end.
- `llm` is the real F3 `LLM` with a fake SDK client (7.1's two methods), so the "one model call"
  is counted at the client (`messages.create`) and in `llm_calls`. The fake replies with tool_use
  blocks shaped like the SDK's (`type`, `id`, `name`, `input`).
- `handlers` is taken to be a mapping from action name to an async `handler(incoming, choice)`.
  `Choice`'s attributes are not named by the contract, so the tests check which handler ran,
  not the choice's fields.
- `Rejected(reason)`: the reason is read from `.reason`, else from the first argument.
- The raw tool input always carries every field (the strict schema makes every property
  required and nullable); the field list is the table in 8.2.
- "Today" is Tue 15 Dec 2026 IST (the message's `sent_at`); the whole run is inside
  `clock.frozen(sent_at)`. Window start (7th cook day before today) is Mon 7 Dec; today + 7 is
  Tue 22 Dec; 13 and 20 Dec are Sundays.
- "No change" is checked as: every table other than `events`, `llm_calls`, `runs`,
  `bot_messages`, `bot_offset` and `schema_migrations` is the same before and after.
- show_plan with from_date after to_date is taken to be `date_window` (it is in the date-window
  paragraph); a string over 200 characters is taken to be `bad_fields`.
- `Rejected.field` (8.2, E1 tuning, 12 Dec): a missing key or an extra key is a wrong key set
  (`keys`); a null or empty required field, a set field the action doesn't take, a wrong type or
  enum value names that field; a reversed show_plan range may name either date; a bill line on
  an unknown bill names `bill_id`; an unknown action has None.

Every model and Telegram call goes to a fake that records calls; no network (the H7 plugin would
fail the run). Dish names, IDs and texts below are synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
REPO_ROOT = Path(__file__).resolve().parent.parent
IMPORT_SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
CATALOG = Path(__file__).resolve().parent / "fixtures" / "b2" / "catalog.json"

# Synthetic allow-list (invented IDs).
K_USER, K_CHAT = 7_100_000_011, 7_100_000_011
W_USER, W_CHAT = 7_100_000_012, 7_200_000_012
BOT_USERS_RAW = json.dumps(
    [
        {"user_id": K_USER, "chat_id": K_CHAT, "role": "k", "admin": True, "told_cook": False},
        {"user_id": W_USER, "chat_id": W_CHAT, "role": "w", "admin": False, "told_cook": True},
    ]
)

SENT_AT = datetime(2026, 12, 15, 4, 30, tzinfo=UTC)  # Tue 15 Dec 2026, 10:00 IST
TODAY = date(2026, 12, 15)

# prd 5.7 with each pair split, plus three with no change (tech-design 8.2).
EXPECTED_ACTIONS = {
    "show_plan",
    "show_shopping_list",
    "show_notes",
    "admin_summary",
    "show_spend",
    "swap_meal",
    "skip_day",
    "unskip_day",
    "skip_meal",
    "unskip_meal",
    "set_meal_status",
    "add_note",
    "cancel_note",
    "told_cook",
    "correct_bill_line",
    "plan_now",
    "bill_save_anyway",
    "bill_discard",
    "help",
    "out_of_scope",
    "unclear",
}

# Actions that go to a handler (8.2 step 5); help, out_of_scope and unclear are answered by B2.
HANDLED_ACTIONS = EXPECTED_ACTIONS - {"help", "out_of_scope", "unclear"}

FIELDS = [
    "from_date",
    "to_date",
    "month",
    "group_by",
    "source",
    "date",
    "slot",
    "dish",
    "preference",
    "reason",
    "status",
    "actual_dish",
    "note_type",
    "item",
    "qty",
    "price",
    "note_id",
    "answer",
    "bill_id",
    "line",
    "field",
    "value",
    "question",
]

UNCHANGED_EXEMPT = {"events", "llm_calls", "runs", "bot_messages", "bot_offset"}


def raw(action: Any, **fields: Any) -> dict[str, Any]:
    """A tool input as the strict schema shapes it: every field present, null unless given."""
    out: dict[str, Any] = {"action": action}
    out.update(dict.fromkeys(FIELDS))
    out.update(fields)
    return out


VALID_SKIP = raw("skip_day", date="2026-12-16")  # tomorrow: in the window


# --------------------------------------------------------------------------- fake model


def usage(input_tokens: int = 900, output_tokens: int = 150) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )


def tool_use(payload: dict[str, Any], name: str = "choose_action", n: int = 1) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=f"toolu_fake_{n}", name=name, input=payload)


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def thinking_block() -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking="synthetic reasoning", signature="sig")


def reply(blocks: list[Any], stop_reason: str = "tool_use") -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=blocks,
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=usage(),
    )


@dataclass
class FakeMessages:
    outcomes: list[Any]
    created: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if not self.outcomes:
            raise AssertionError("B2 test: more model calls than planned (one per message)")
        return self.outcomes.pop(0)


class FakeModel:
    def __init__(self, outcomes: list[Any]) -> None:
        self.messages = FakeMessages(list(outcomes))


# --------------------------------------------------------------------------- fake Telegram


@dataclass
class FakeTelegram:
    batches: list[list[Any]] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def get_updates(self, offset: int | None, timeout: int) -> list[Any]:
        return self.batches.pop(0) if self.batches else []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.calls.append(("send_message", (chat_id, text)))

    async def answer_callback(self, callback_id: str) -> None:
        self.calls.append(("answer_callback", callback_id))

    def sent(self) -> list[tuple[int, str]]:
        return [args for name, args in self.calls if name == "send_message"]

    def texts(self) -> list[str]:
        return [text for _chat, text in self.sent()]


@dataclass
class Handler:
    """Fake action handler (B3 and later add real ones). Records calls and sends seen so far."""

    client: FakeTelegram
    got: list[tuple[Any, Any]] = field(default_factory=list)
    sent_before: list[int] = field(default_factory=list)

    async def __call__(self, incoming: Any, choice: Any) -> None:
        self.got.append((incoming, choice))
        self.sent_before.append(len(self.client.sent()))


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    db_path: Path
    intent_mod: Any
    actions_mod: Any
    poller_mod: Any
    telegram_mod: Any
    llm_mod: Any
    clock_mod: Any

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def snapshot(self, exempt: set[str] = UNCHANGED_EXEMPT) -> dict[str, list[tuple[Any, ...]]]:
        out: dict[str, list[tuple[Any, ...]]] = {}
        with sqlite3.connect(self.db_path) as conn:
            names = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for name in names:
                if name in exempt:
                    continue
                cur = conn.execute(f'SELECT * FROM "{name}"')  # noqa: S608 (names from schema)
                out[name] = sorted(cur.fetchall(), key=repr)
        return out

    def bot_message_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE type = 'bot_message' ORDER BY rowid"
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            payload = item["payload"]
            item["payload"] = json.loads(payload) if isinstance(payload, str) else payload
            out.append(item)
        return out

    def bot_message_rows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM bot_messages ORDER BY id")]

    def llm_rows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM llm_calls ORDER BY id")]

    def run_rows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY id")]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    for name in ("TELEGRAM_BOT_TOKEN", "BOT_USERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        main = importlib.import_module("app.main")
        from fastapi.testclient import TestClient

        with TestClient(main.app):
            pass  # startup applies every migration
    except ImportError as exc:
        pytest.fail(f"B2: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(IMPORT_SCRIPT), str(CATALOG)],
        cwd=REPO_ROOT,
        env={**os.environ, DB_ENV: str(db_path)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"B2 setup: catalog import failed: {result.stderr[-500:]}"
    try:
        intent_mod = importlib.import_module("app.bot.intent")
        actions_mod = importlib.import_module("app.bot.actions")
    except ImportError as exc:
        pytest.fail(f"B2: app.bot.intent / app.bot.actions do not exist yet (8.2): {exc!r}")
    return Env(
        db_path,
        intent_mod,
        actions_mod,
        importlib.import_module("app.bot.poller"),
        importlib.import_module("app.bot.telegram"),
        importlib.import_module("app.llm"),
        importlib.import_module("app.clock"),
    )


@dataclass
class Bot:
    env: Env
    model: FakeModel
    telegram: FakeTelegram
    poller: Any
    handlers: dict[str, Handler]
    next_update: int = 100

    def send(self, text: str, *, role: str = "k") -> None:
        user, chat = (K_USER, K_CHAT) if role == "k" else (W_USER, W_CHAT)
        update = self.env.telegram_mod.Update(
            update_id=self.next_update,
            user_id=user,
            chat_id=chat,
            chat_type="private",
            text=text,
            sent_at=SENT_AT,
        )
        self.next_update += 1
        self.telegram.batches.append([update])
        with self.env.clock_mod.frozen(SENT_AT):
            fetched = asyncio.run(self.poller.poll_once(timeout=0))
        assert fetched == 1

    @property
    def created(self) -> list[dict[str, Any]]:
        return self.model.messages.created

    def texts(self) -> list[str]:
        return self.telegram.texts()

    def handled(self, name: str) -> int:
        return len(self.handlers[name].got)


def make_bot(env: Env, outcomes: list[Any], handlers: list[str] | set[str] | None = None) -> Bot:
    """Poller -> Intent -> real LLM with a fake model; fake Telegram; fake handlers by name."""
    model = FakeModel(outcomes)
    llm = env.llm_mod.LLM(env.db_path, model, month_cap_usd=14.0, now=lambda: SENT_AT)
    telegram = FakeTelegram()
    fakes = {name: Handler(telegram) for name in handlers or ()}
    intent = env.intent_mod.Intent(env.db_path, llm, telegram, handlers=fakes or None)
    users = env.poller_mod.load_users(BOT_USERS_RAW)
    poller = env.poller_mod.Poller(env.db_path, telegram, users, on_text=intent.on_text)
    return Bot(env, model, telegram, poller, fakes)


def request_text(request: dict[str, Any]) -> str:
    messages = request.get("messages") or []
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        else:
            for block in content or []:
                text = block.get("text") if isinstance(block, dict) else getattr(block, "text", "")
                parts.append(text or "")
    return "\n".join(parts)


def reason_of(exc: BaseException) -> Any:
    found = getattr(exc, "reason", None)
    if found is None and exc.args:
        found = exc.args[0]
    return found


def one_event(env: Env) -> dict[str, Any]:
    events = env.bot_message_events()
    assert len(events) == 1, f"8.2 step 7: one bot_message event per message, got {len(events)}"
    return events[0]


# --------------------------------------------------------------------------- B5: the tool


def test_B5_actions_are_exactly_prd_5_7(env: Env) -> None:
    assert set(env.actions_mod.ACTIONS) == EXPECTED_ACTIONS


def test_B5_tool_is_strict_enum_with_no_extra_fields(env: Env) -> None:
    tool = env.intent_mod.TOOL
    assert tool["name"] == "choose_action"
    assert tool.get("strict") is True, "8.2 Tool: strict: true"
    schema = tool["input_schema"]
    assert schema.get("additionalProperties") is False
    props = schema["properties"]
    assert set(props) == {"action", *FIELDS}
    assert set(schema.get("required", [])) == {"action", *FIELDS}
    assert set(props["action"]["enum"]) == EXPECTED_ACTIONS


# --------------------------------------------------------------------------- B5: validate

VALID_CASES = {
    "show_plan_full_window": raw("show_plan", from_date="2026-12-07", to_date="2026-12-22"),
    "show_shopping_list": raw("show_shopping_list"),
    "show_notes": raw("show_notes"),
    "admin_summary": raw("admin_summary"),
    "show_spend_this_month": raw("show_spend", month="2026-12", group_by="category"),
    "show_spend_11_months_back": raw("show_spend", month="2026-01", group_by="store"),
    "swap_meal_named_dish_any_case": raw(
        "swap_meal", date="2026-12-15", slot="lunch", dish="  quillberry KOOTU "
    ),
    "swap_meal_preference": raw("swap_meal", date="2026-12-22", slot="dinner", preference="light"),
    "skip_day_today_plus_7": raw("skip_day", date="2026-12-22", reason="guests"),
    "unskip_day": raw("unskip_day", date="2026-12-16"),
    "skip_meal_blank_reason": raw("skip_meal", date="2026-12-16", slot="lunch", reason="   "),
    "unskip_meal": raw("unskip_meal", date="2026-12-17", slot="dinner"),
    "set_meal_status_window_start": raw(
        "set_meal_status",
        date="2026-12-07",
        slot="lunch",
        status="changed",
        actual_dish="Driftseed Poriyal",
    ),
    "set_meal_status_today": raw(
        "set_meal_status", date="2026-12-15", slot="dinner", status="skipped"
    ),
    "add_note_exclude_item": raw("add_note", note_type="exclude_item", item="okra"),
    "add_note_exclude_dish": raw("add_note", note_type="exclude_dish", dish="Quillberry Kootu"),
    "add_note_item_bought": raw("add_note", note_type="item_bought", item="okra", qty=2, price=80),
    "add_note_event": raw("add_note", note_type="event", date="2026-12-19"),
    "add_note_other": raw("add_note", note_type="other"),
    "told_cook_yesterday": raw("told_cook", date="2026-12-14", answer="yes"),
    "told_cook_window_start": raw("told_cook", date="2026-12-07", answer="no"),
    "plan_now": raw("plan_now"),
    "help": raw("help"),
    "out_of_scope": raw("out_of_scope"),
    "unclear": raw("unclear", question="Which day, Thursday or Friday?"),
    "string_200_after_trim": raw("skip_day", date="2026-12-16", reason="  " + "r" * 200 + "  "),
}

REJECT_CASES: dict[str, tuple[dict[str, Any], str]] = {
    # an action outside 5.7
    "unknown_action": (raw("cancel_all_meals", date="2026-12-16"), "unknown_action"),
    "action_null": (raw(None), "unknown_action"),
    "action_not_text": (raw(5), "unknown_action"),
    # an extra field, a non-null field the action doesn't take, missing or wrong fields
    "extra_key": ({**raw("skip_day", date="2026-12-16"), "force": True}, "bad_fields"),
    "field_action_does_not_take": (raw("skip_day", date="2026-12-16", slot="lunch"), "bad_fields"),
    "read_action_with_field": (raw("show_notes", date="2026-12-16"), "bad_fields"),
    "missing_required_null": (raw("skip_meal", date="2026-12-16"), "bad_fields"),
    "missing_required_empty": (raw("skip_day", date=""), "bad_fields"),
    "missing_key": (
        {k: v for k, v in raw("skip_day", date="2026-12-16").items() if k != "date"},
        "bad_fields",
    ),
    "slot_enum": (raw("skip_meal", date="2026-12-16", slot="breakfast"), "bad_fields"),
    "date_not_text": (raw("skip_day", date=20261216), "bad_fields"),
    "date_not_iso": (raw("skip_day", date="16/12/2026"), "bad_fields"),
    "group_by_enum": (raw("show_spend", month="2026-12", group_by="item"), "bad_fields"),
    "month_format": (raw("show_spend", month="Dec 2026", group_by="store"), "bad_fields"),
    "answer_enum": (raw("told_cook", date="2026-12-14", answer="maybe"), "bad_fields"),
    "status_enum": (
        raw("set_meal_status", date="2026-12-14", slot="lunch", status="planned"),
        "bad_fields",
    ),
    "note_type_enum": (raw("add_note", note_type="shopping", item="okra"), "bad_fields"),
    "exclude_dish_needs_dish": (raw("add_note", note_type="exclude_dish"), "bad_fields"),
    "use_soon_needs_item": (raw("add_note", note_type="use_soon"), "bad_fields"),
    "item_bought_needs_price": (
        raw("add_note", note_type="item_bought", item="okra", qty=2),
        "bad_fields",
    ),
    "event_needs_date": (raw("add_note", note_type="event"), "bad_fields"),
    "unclear_needs_question": (raw("unclear"), "bad_fields"),
    "string_over_200": (raw("skip_day", date="2026-12-16", reason="r" * 201), "bad_fields"),
    # a date outside the window
    "skip_day_today_plus_8": (raw("skip_day", date="2026-12-23"), "date_window"),
    "skip_day_sunday": (raw("skip_day", date="2026-12-20"), "date_window"),
    "skip_day_yesterday": (raw("skip_day", date="2026-12-14"), "date_window"),
    "unskip_day_past": (raw("unskip_day", date="2026-12-14"), "date_window"),
    "swap_meal_yesterday": (raw("swap_meal", date="2026-12-14", slot="lunch"), "date_window"),
    "swap_meal_sunday": (raw("swap_meal", date="2026-12-20", slot="dinner"), "date_window"),
    "skip_meal_today_plus_8": (raw("skip_meal", date="2026-12-23", slot="lunch"), "date_window"),
    "unskip_meal_sunday": (raw("unskip_meal", date="2026-12-13", slot="lunch"), "date_window"),
    "set_meal_status_future": (
        raw("set_meal_status", date="2026-12-16", slot="lunch", status="skipped"),
        "date_window",
    ),
    "set_meal_status_before_window": (
        raw("set_meal_status", date="2026-12-05", slot="lunch", status="skipped"),
        "date_window",
    ),
    "set_meal_status_sunday": (
        raw("set_meal_status", date="2026-12-13", slot="dinner", status="skipped"),
        "date_window",
    ),
    "told_cook_future": (raw("told_cook", date="2026-12-16", answer="yes"), "date_window"),
    "told_cook_before_window": (raw("told_cook", date="2026-12-05", answer="yes"), "date_window"),
    "show_plan_before_window": (
        raw("show_plan", from_date="2026-12-05", to_date="2026-12-15"),
        "date_window",
    ),
    "show_plan_after_window": (
        raw("show_plan", from_date="2026-12-15", to_date="2026-12-23"),
        "date_window",
    ),
    "show_plan_reversed": (
        raw("show_plan", from_date="2026-12-18", to_date="2026-12-16"),
        "date_window",
    ),
    "show_spend_12_months_back": (
        raw("show_spend", month="2025-12", group_by="category"),
        "date_window",
    ),
    "show_spend_next_month": (raw("show_spend", month="2027-01", group_by="store"), "date_window"),
    "add_note_date_past_window": (
        raw("add_note", note_type="event", date="2026-12-23"),
        "date_window",
    ),
    # references that don't exist
    "unknown_dish": (
        raw("swap_meal", date="2026-12-16", slot="lunch", dish="Sunleaf Kurma"),
        "unknown_ref",
    ),
    "inactive_dish": (
        raw("swap_meal", date="2026-12-16", slot="dinner", dish="Moonpetal Rasam"),
        "unknown_ref",
    ),
    "unknown_actual_dish": (
        raw(
            "set_meal_status",
            date="2026-12-14",
            slot="lunch",
            status="changed",
            actual_dish="Sunleaf Kurma",
        ),
        "unknown_ref",
    ),
    "unknown_note": (raw("cancel_note", note_id=4242), "unknown_ref"),
    "unknown_bill_discard": (raw("bill_discard", bill_id=4242), "unknown_ref"),
    "unknown_bill_save": (raw("bill_save_anyway", bill_id=4242), "unknown_ref"),
    "unknown_bill_line": (
        raw("correct_bill_line", bill_id=4242, line=1, field="item", value="okra"),
        "unknown_ref",
    ),
}


@pytest.mark.parametrize("case", sorted(VALID_CASES))
def test_B5_validate_accepts_in_window_choices(env: Env, case: str) -> None:
    """Control: the checks below must not pass by rejecting everything."""
    with env.connect() as conn:
        env.actions_mod.validate(conn, dict(VALID_CASES[case]), today=TODAY)


@pytest.mark.parametrize("case", sorted(REJECT_CASES))
def test_B5_validate_rejects_with_reason(env: Env, case: str) -> None:
    payload, expected = REJECT_CASES[case]
    with env.connect() as conn, pytest.raises(env.actions_mod.Rejected) as caught:
        env.actions_mod.validate(conn, dict(payload), today=TODAY)
    assert reason_of(caught.value) == expected


# 8.2 Validation (E1 tuning, 12 Dec): `Rejected.field` names the choose_action field that failed
# for bad_fields, date_window and unknown_ref (`keys` when the key set itself is wrong), else
# None. A set means the contract leaves the choice among those fields open.
REJECT_FIELDS: dict[str, str | set[str] | None] = {
    "unknown_action": None,
    "action_null": None,
    "action_not_text": None,
    "extra_key": "keys",
    "field_action_does_not_take": "slot",
    "read_action_with_field": "date",
    "missing_required_null": "slot",
    "missing_required_empty": "date",
    "missing_key": "keys",
    "slot_enum": "slot",
    "date_not_text": "date",
    "date_not_iso": "date",
    "group_by_enum": "group_by",
    "month_format": "month",
    "answer_enum": "answer",
    "status_enum": "status",
    "note_type_enum": "note_type",
    "exclude_dish_needs_dish": "dish",
    "use_soon_needs_item": "item",
    "item_bought_needs_price": "price",
    "event_needs_date": "date",
    "unclear_needs_question": "question",
    "string_over_200": "reason",
    "skip_day_today_plus_8": "date",
    "skip_day_sunday": "date",
    "skip_day_yesterday": "date",
    "unskip_day_past": "date",
    "swap_meal_yesterday": "date",
    "swap_meal_sunday": "date",
    "skip_meal_today_plus_8": "date",
    "unskip_meal_sunday": "date",
    "set_meal_status_future": "date",
    "set_meal_status_before_window": "date",
    "set_meal_status_sunday": "date",
    "told_cook_future": "date",
    "told_cook_before_window": "date",
    "show_plan_before_window": "from_date",
    "show_plan_after_window": "to_date",
    "show_plan_reversed": {"from_date", "to_date"},
    "show_spend_12_months_back": "month",
    "show_spend_next_month": "month",
    "add_note_date_past_window": "date",
    "unknown_dish": "dish",
    "inactive_dish": "dish",
    "unknown_actual_dish": "actual_dish",
    "unknown_note": "note_id",
    "unknown_bill_discard": "bill_id",
    "unknown_bill_save": "bill_id",
    "unknown_bill_line": "bill_id",
}


@pytest.mark.parametrize("case", sorted(REJECT_CASES))
def test_B5_rejected_names_the_failed_field(env: Env, case: str) -> None:
    payload, expected_reason = REJECT_CASES[case]
    with env.connect() as conn, pytest.raises(env.actions_mod.Rejected) as caught:
        env.actions_mod.validate(conn, dict(payload), today=TODAY)
    assert reason_of(caught.value) == expected_reason
    assert hasattr(caught.value, "field"), "8.2: Rejected carries `field` (E1 tuning, 12 Dec)"
    got = caught.value.field
    want = REJECT_FIELDS[case]
    if isinstance(want, set):
        assert got in want, f"8.2: Rejected.field for {case} is {got!r}, expected one of {want}"
    else:
        assert got == want, f"8.2: Rejected.field for {case} is {got!r}, expected {want!r}"


def test_B5_validate_never_writes(env: Env) -> None:
    before = env.snapshot(exempt=set())
    with env.connect() as conn:
        for payload in VALID_CASES.values():
            env.actions_mod.validate(conn, dict(payload), today=TODAY)
        for payload, _reason in REJECT_CASES.values():
            try:
                env.actions_mod.validate(conn, dict(payload), today=TODAY)
            except env.actions_mod.Rejected:
                pass
        conn.commit()
    assert env.snapshot(exempt=set()) == before, "8.2: validation never writes"


# --------------------------------------------------------------------------- B5: end to end

MARKER = "zzb2marker"

B5_FLOWS: dict[str, tuple[dict[str, Any], str, str, str, bool]] = {
    # case: (tool input, reply constant, reason logged, event action, model_ok)
    "action_outside_5_7": (
        raw("cancel_all_meals", date="2026-12-16"),
        "CLARIFY",
        "unknown_action",
        "invalid",
        False,
    ),
    "extra_field": (
        {**raw("skip_day", date="2026-12-16"), "force": True},
        "CLARIFY",
        "bad_fields",
        "skip_day",
        True,
    ),
    "date_outside_window": (
        raw("skip_day", date="2026-12-23"),
        "CLARIFY_DATE",
        "date_window",
        "skip_day",
        True,
    ),
    "sunday": (
        raw("skip_meal", date="2026-12-20", slot="lunch"),
        "CLARIFY_DATE",
        "date_window",
        "skip_meal",
        True,
    ),
    "unknown_dish": (
        raw("swap_meal", date="2026-12-16", slot="lunch", dish="Sunleaf Kurma"),
        "CLARIFY_REF",
        "unknown_ref",
        "swap_meal",
        True,
    ),
}


@pytest.mark.parametrize("case", sorted(B5_FLOWS))
def test_B5_rejected_choice_logged_one_clarifying_question_no_change(
    env: Env, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    payload, constant, reason, event_action, model_ok = B5_FLOWS[case]
    bot = make_bot(env, [reply([tool_use(payload)])], handlers=HANDLED_ACTIONS)
    before = env.snapshot()
    caplog.set_level(logging.INFO)

    bot.send(f"please do the thing {MARKER}")

    assert len(bot.created) == 1, "one model call per message; no retry after a rejection"
    assert bot.telegram.sent() == [(K_CHAT, getattr(env.intent_mod, constant))], (
        f"B5: one clarifying question ({constant}) and nothing else"
    )
    assert all(not h.got for h in bot.handlers.values()), "B5: a rejected choice was handled"
    assert env.snapshot() == before, "B5: a rejected choice changed something"

    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any(reason in m for m in logged), f"B5: the reason code {reason} was not logged"
    assert not any(MARKER in m for m in logged), "8.2 step 3: the reason code only, no text"

    event = one_event(env)
    p = event["payload"]
    assert p["action"] == event_action
    assert p["fields_ok"] is False
    assert p["model_ok"] is model_ok
    assert p["clarify_turn"] == 1
    assert MARKER not in json.dumps(p), "prd 8.6: no message text in events"
    assert [r["outcome"] for r in env.run_rows()] == ["rejected"]


def test_B5_valid_choice_reaches_its_handler_and_is_recorded(env: Env) -> None:
    """Control for the rejection tests: the same path with an in-window choice."""
    bot = make_bot(env, [reply([tool_use(VALID_SKIP)])], handlers=["skip_day"])
    before = env.snapshot()

    bot.send(f"skip tomorrow {MARKER}")

    assert len(bot.created) == 1
    request = bot.created[0]
    assert request.get("tools") == [env.intent_mod.TOOL]
    assert request.get("tool_choice") == {"type": "auto"}
    assert [m["role"] for m in request["messages"]] == ["user"], "8.2: one user message"
    assert MARKER in request_text(request), "8.2 Context: the message text is in <message>"

    assert bot.handled("skip_day") == 1, "8.2 step 5: the registered handler runs once"
    assert bot.texts() == [], "the fake handler sends nothing, so nothing else may be sent"
    assert env.snapshot() == before, "B2 itself never changes a meal, day, note or bill"

    event = one_event(env)
    p = event["payload"]
    assert p["action"] == "skip_day"
    assert p["fields_ok"] is True and p["model_ok"] is True
    assert p["clarify_turn"] == 0
    assert p["user_role"] == "k"
    assert p["message_id"] == env.bot_message_rows()[-1]["id"]
    assert p["cost_usd"] == pytest.approx(sum(r["cost_usd"] for r in env.llm_rows()))
    assert event["device_role"] == "household"
    assert MARKER not in json.dumps(p)
    runs = env.run_rows()
    assert [(r["kind"], r["outcome"]) for r in runs] == [("bot_message", "ok")]


def test_B5_valid_choice_without_handler_gets_not_yet(env: Env) -> None:
    bot = make_bot(env, [reply([tool_use(VALID_SKIP)])])
    before = env.snapshot()
    bot.send("skip tomorrow")
    assert bot.texts() == [env.intent_mod.NOT_YET]
    assert env.snapshot() == before
    assert one_event(env)["payload"]["fields_ok"] is True


# --------------------------------------------------------------------------- B10

B10_REPLIES: dict[str, tuple[Any, str]] = {
    # case: (model reply, event action)
    "no_tool_call": (reply([text_block("I am not sure.")], stop_reason="end_turn"), "unclear"),
    "max_tokens_no_tool_call": (
        reply([thinking_block(), text_block("partial")], stop_reason="max_tokens"),
        "unclear",
    ),
    "max_tokens_with_tool_call": (reply([tool_use(VALID_SKIP)], stop_reason="max_tokens"), ""),
    "refusal_with_tool_call": (reply([tool_use(VALID_SKIP)], stop_reason="refusal"), ""),
    "other_tool": (reply([tool_use(VALID_SKIP, name="delete_everything")]), ""),
}


@pytest.mark.parametrize("case", sorted(B10_REPLIES))
def test_B10_no_usable_tool_call_is_unclear_with_no_change(env: Env, case: str) -> None:
    model_reply, event_action = B10_REPLIES[case]
    bot = make_bot(env, [model_reply], handlers=["skip_day"])
    before = env.snapshot()

    bot.send("skip tomorrow")

    assert len(bot.created) == 1, "no retry: one model call per message"
    assert bot.texts() == [env.intent_mod.CLARIFY], "B10: the unclear state asks one question"
    assert bot.handled("skip_day") == 0, "B10: an unusable reply reached a handler"
    assert env.snapshot() == before, "B10: no change"
    p = one_event(env)["payload"]
    assert p["fields_ok"] is False
    assert p["clarify_turn"] == 1
    if event_action:
        assert p["action"] == event_action
        assert p["model_ok"] is False


def test_B10_thinking_and_text_blocks_are_ignored(env: Env) -> None:
    """Control: a usable tool call next to thinking and text blocks is not the unclear state."""
    blocks = [thinking_block(), text_block("Sure."), tool_use(VALID_SKIP)]
    bot = make_bot(env, [reply(blocks)], handlers=["skip_day"])
    bot.send("skip tomorrow")
    assert bot.handled("skip_day") == 1
    assert bot.texts() == []


def test_B10_unclear_action_sends_the_models_question(env: Env) -> None:
    bot = make_bot(env, [reply([tool_use(raw("unclear", question="Which day, Thu or Fri?"))])])
    before = env.snapshot()
    bot.send("skip it")
    assert bot.texts() == ["Which day, Thu or Fri?"]
    assert env.snapshot() == before
    p = one_event(env)["payload"]
    assert p["action"] == "unclear"
    assert p["clarify_turn"] == 1


def test_B10_unclear_question_is_cleaned_and_capped(env: Env) -> None:
    question = "Which\x00 day\x07 do you mean?\x1b[31m " + "q" * 400
    bot = make_bot(env, [reply([tool_use(raw("unclear", question=question))])])
    bot.send("skip it")
    texts = bot.texts()
    assert len(texts) == 1
    sent = texts[0]
    assert len(sent) <= 200, "8.2 step 4: cut to 200 characters"
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in sent), "control characters removed"
    assert sent.startswith("Which day do you mean?")


def test_B10_third_unclear_turn_lists_capabilities(env: Env) -> None:
    unclear = reply([text_block("?")], stop_reason="end_turn")
    bot = make_bot(env, [unclear, unclear, unclear, unclear])
    for n in range(4):
        bot.send(f"hmm {n}")
    intent = env.intent_mod
    assert bot.texts() == [
        intent.CLARIFY,
        intent.CLARIFY,
        intent.CAPABILITIES,
        intent.CLARIFY,
    ], "prd 4.2: after two unclear turns it lists what it can do, then the count starts again"
    turns = [e["payload"]["clarify_turn"] for e in env.bot_message_events()]
    assert turns[:3] == [1, 2, 3]
    assert len(bot.created) == 4


def test_B10_clarify_count_is_per_role_and_reset_by_a_valid_message(env: Env) -> None:
    unclear = reply([text_block("?")], stop_reason="end_turn")
    valid = reply([tool_use(VALID_SKIP)])
    bot = make_bot(env, [unclear, unclear, valid, unclear])
    bot.send("hmm", role="k")
    bot.send("hmm", role="w")  # w's turn does not add to k's
    bot.send("skip tomorrow", role="k")  # valid: k's count back to 0
    bot.send("hmm again", role="k")
    turns = [
        (e["payload"]["user_role"], e["payload"]["clarify_turn"]) for e in env.bot_message_events()
    ]
    assert turns == [("k", 1), ("w", 1), ("k", 0), ("k", 1)]


# --------------------------------------------------------------------------- G6


def test_G6_day_phrase(env: Env) -> None:
    phrase = env.actions_mod.day_phrase
    assert phrase(date(2026, 12, 15), TODAY) == "today"
    assert phrase(date(2026, 12, 16), TODAY) == "tomorrow"
    assert phrase(date(2026, 12, 17), TODAY) == "Thursday"
    assert phrase(date(2026, 12, 18), TODAY) == "Friday"
    assert phrase(date(2026, 12, 21), TODAY) == "Monday"
    assert phrase(date(2026, 12, 22), TODAY) == "Tue 22 Dec"
    assert phrase(date(2026, 12, 14), TODAY) == "Mon 14 Dec"


SWAP_THU = raw("swap_meal", date="2026-12-17", slot="dinner")
SKIP_FRI = raw("skip_day", date="2026-12-18")


def test_G6_swap_thu_and_skip_fri(env: Env) -> None:
    """prd 12 G6: "swap Thu and skip Fri" -> swap proposed, then "And skip Friday too?"."""
    model_reply = reply([tool_use(SWAP_THU, n=1), tool_use(SKIP_FRI, n=2)])
    bot = make_bot(env, [model_reply], handlers=["swap_meal", "skip_day"])
    before = env.snapshot()
    bot.send("swap Thu and skip Fri")

    assert len(bot.created) == 1, "one model call for both actions"
    assert bot.handled("swap_meal") == 1, "G6: the first action goes to its handler (proposal)"
    assert bot.handled("skip_day") == 0, "prd 5.7 rule 4: one message, one action"
    assert bot.texts() == ["And skip Friday too?"]
    assert bot.handlers["swap_meal"].sent_before == [0], (
        "8.2 step 6: the follow-up is sent after the handler"
    )
    assert env.snapshot() == before
    p = one_event(env)["payload"]
    assert (p["action"], p["fields_ok"], p["model_ok"]) == ("swap_meal", True, True)


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        (raw("skip_day", date="2026-12-18"), "And skip Friday too?"),
        (raw("unskip_day", date="2026-12-16"), "And unskip tomorrow too?"),
        (raw("skip_meal", date="2026-12-18", slot="dinner"), "And skip Friday dinner too?"),
        (raw("swap_meal", date="2026-12-17", slot="lunch"), "And change Thursday lunch too?"),
        (raw("skip_day", date="2026-12-22"), "And skip Tue 22 Dec too?"),
    ],
)
def test_G6_follow_up_is_written_by_code(env: Env, second: dict[str, Any], expected: str) -> None:
    bot = make_bot(env, [reply([tool_use(SWAP_THU, n=1), tool_use(second, n=2)])])
    bot.send("two things")
    assert bot.texts() == [env.intent_mod.NOT_YET, expected]


def test_G6_invalid_second_action_gets_one_at_a_time(env: Env) -> None:
    sunday = raw("skip_day", date="2026-12-20")
    bot = make_bot(env, [reply([tool_use(SWAP_THU, n=1), tool_use(sunday, n=2)])])
    bot.send("two things")
    assert bot.texts() == [env.intent_mod.NOT_YET, env.intent_mod.ONE_AT_A_TIME]


def test_G6_third_action_is_ignored(env: Env) -> None:
    third = raw("skip_meal", date="2026-12-19", slot="lunch")
    bot = make_bot(
        env, [reply([tool_use(SWAP_THU, n=1), tool_use(SKIP_FRI, n=2), tool_use(third, n=3)])]
    )
    bot.send("three things")
    assert bot.texts() == [env.intent_mod.NOT_YET, "And skip Friday too?"]


def test_G6_invalid_first_action_only_clarifies(env: Env) -> None:
    bad_first = raw("swap_meal", date="2026-12-20", slot="dinner")  # Sunday
    model_reply = reply([tool_use(bad_first, n=1), tool_use(SKIP_FRI, n=2)])
    bot = make_bot(env, [model_reply], handlers=["swap_meal", "skip_day"])
    bot.send("two things")
    assert bot.texts() == [env.intent_mod.CLARIFY_DATE]
    assert bot.handled("swap_meal") == 0 and bot.handled("skip_day") == 0


# --------------------------------------------------------------------------- G7


def _long_text() -> str:
    head = ("skip friday dinner please " * 60)[:1000]
    tail = (" zzg7tail" * 600)[: 5000 - 1000]
    text = head + tail
    assert len(text) == 5000
    return text


@pytest.mark.parametrize(
    "model_reply",
    [
        reply([tool_use(raw("skip_meal", date="2026-12-18", slot="dinner"))]),
        reply([text_block("?")], stop_reason="end_turn"),
    ],
    ids=["valid_choice", "no_tool_call"],
)
def test_G7_5000_characters_cut_to_1000_with_note_and_one_model_call(
    env: Env, model_reply: Any
) -> None:
    text = _long_text()
    bot = make_bot(env, [model_reply])

    bot.send(text)

    assert len(bot.created) == 1, "G7: exactly one model call for the cut message"
    assert len(env.llm_rows()) == 1, "G7: exactly one llm_calls row"
    sent_text = request_text(bot.created[0])
    assert text[:1000] in sent_text, "G7: the model sees the first 1,000 characters"
    assert "zzg7tail" not in sent_text, "G7: nothing past 1,000 characters reaches the model"
    texts = bot.texts()
    assert texts[0] == env.poller_mod.CUT_NOTE, "G7: the note comes before any other reply"
    assert len(texts) == 2, "G7: the note, then one reply"
    p = one_event(env)["payload"]
    assert p["message_id"] == env.bot_message_rows()[-1]["id"]
    assert "zzg7tail" not in json.dumps(p) and "skip friday" not in json.dumps(p)
