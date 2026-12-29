"""Bot intent: one message to one action (issue B2; contract in tech-design 8.2).

`Intent.on_text` is the poller's text handler (tech-design 8.1 step 7). For each message it
starts a `bot_message` run, makes exactly one `bot_intent` model call with the one tool
`choose_action` (strict schema, `tool_choice` auto), validates the answer in code
(`app.bot.actions.validate`) and then either asks one clarifying question, answers help or
out-of-scope, or hands the valid choice to the handler registered for its action (B3 and later
issues add those). Last, it writes the `bot_message` event with the chosen action and no text.

The model never changes anything here: B2 itself never writes to a meal, day, note or bill.
Household text reaches the model only inside escaped data blocks, and the only model text the
household reads is the clarify question, with control characters removed and capped
(tech-design 16.5). Logs carry reason codes and exception types, never message text.
"""

from __future__ import annotations

import asyncio
import contextvars
import html
import logging
import sqlite3
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import __version__, alerts, clock, db, events
from app.bot import actions, report
from app.bot.actions import ACTIONS, FIELD_TYPES, Choice, Rejected
from app.bot.poller import Incoming
from app.bot.replies import Reads, parse_command
from app.bot.telegram import TelegramClient
from app.llm import LLM, CapExceeded, LLMError

log = logging.getLogger(__name__)

PROMPT = "bot_intent"
PURPOSE = "bot_intent"
RUN_KIND = "bot_message"
TOOL_NAME = "choose_action"
QUESTION_MAX = 200
BILLS_SHOWN = 10  # most recent bills in the intent context (B9, 8.9)
PENDING_FOR = timedelta(minutes=30)  # [guess], same as a proposal's life (prd 4.2)
HELP_AFTER = 3  # the 3rd unclear turn in a row lists what the bot can do (prd 4.2)
MODEL_DOWN_AGAIN = timedelta(hours=3)  # [guess] B4, tech-design 8.5: say "model down" again

CLARIFY = 'Sorry, I didn\'t get that. Could you say it another way, like "skip Friday" or "what\'s for dinner"?'  # noqa: E501
CLARIFY_DATE = (
    "Which day? I can change the next 7 days (not Sundays), and record what happened on the "
    "last 7 cook days."
)
CLARIFY_REF = "Which one? Please use the dish or note name as I show it."
CAPABILITIES = (
    "I can show the plan for any day this week, the shopping list, spend and open notes. "
    "I can also swap, skip or unskip a meal or a day, mark what was cooked, add or cancel a "
    "note, fix a bill line, save or discard a bill that failed its check, plan now, and record "
    "whether the cook was told. Every change waits for your Confirm."
)
CANT_YET = "I can't do that yet."
NOT_YET = "I understood that, but I can't do it yet."
ONE_AT_A_TIME = "I can do one thing per message, so please send the other part again after this."
MODEL_DOWN = "I can't read messages right now. /today, /week, /list, /spend and /swap still work."

# `bot_message` actions for messages with no usable choice (8.2 step 7).
ACTION_INVALID = "invalid"
ACTION_UNCLEAR = "unclear"
ACTION_MODEL_UNAVAILABLE = "model_unavailable"
ACTION_MODEL_ERROR = "model_error"
ACTION_LOOP_GUARD = "loop_guard"  # B4: refused by the 50-an-hour guard (8.5)

# The message's `bot_message` run while its handler runs (B5, 8.6: the swap_preference call
# is made in the same run, so the event's cost_usd counts it).
_CURRENT_RUN: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "ladle_bot_run", default=None
)


def current_run_id() -> int | None:
    """The `bot_message` run of the message whose handler is running, else None."""
    return _CURRENT_RUN.get()


_CLARIFY_BY_REASON = {"date_window": CLARIFY_DATE, "unknown_ref": CLARIFY_REF}


def _property(name: str) -> dict[str, Any]:
    """One field of the strict schema. No unions and no optional fields: the API allows at most
    16 union-typed and 24 optional parameters per request (structured-outputs docs, "Schema
    complexity limits", read 10 Dec 2026), and this tool has 23 fields. So "not set" is the
    empty string for text and enums, and 0 for numbers; `validate` reads both as null."""
    kind = FIELD_TYPES[name]
    prop: dict[str, Any] = {"type": kind}
    if name in actions.ENUMS:
        prop["enum"] = ["", *actions.ENUMS[name]]
    return prop


TOOL: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Record an action the household message asks for, with its fields (call it a second "
        "time only for a second, different request). Fields the action does not take are "
        '"" (text) or 0 (numbers). Dates are YYYY-MM-DD.'
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            **{name: _property(name) for name in FIELD_TYPES},
        },
        "required": ["action", *FIELD_TYPES],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class HandlerResult:
    rules_refused: bool = False


Handler = Callable[[Incoming, Choice], Awaitable[HandlerResult | None]]


@dataclass
class _Pending:
    question: str
    last_text: str
    at: datetime
    turns: int


@dataclass
class _Outcome:
    """What one message came to; becomes the bot_message event."""

    action: str
    model_ok: bool = False
    fields_ok: bool = False
    clarify_turn: int = 0
    cost_usd: float = 0.0
    rules_refused: bool = False
    run_outcome: str = "ok"


def message_day(incoming: Incoming) -> date:
    """Today for this message: the IST date it was sent (late messages, B12)."""
    at = incoming.sent_at if incoming.sent_at is not None else clock.now()
    return at.astimezone(clock.IST).date()


def clean_question(text: str) -> str:
    """Model text for the household: control characters removed, spaces folded, capped."""
    kept = "".join(" " if ch in "\t\n\r" else ch for ch in text)
    kept = "".join(ch for ch in kept if unicodedata.category(ch)[0] != "C")
    kept = " ".join(kept.split())
    return kept[:QUESTION_MAX].rstrip()


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def build_context(
    conn: sqlite3.Connection, text: str, today: date, earlier: _Pending | None
) -> str:
    """The one user message (8.2 Context). Every block's text is escaped."""
    start, end = actions.window_start(today), today + timedelta(days=7)
    lines = [f"<today>{today.isoformat()} {today.strftime('%A')}</today>"]

    plan = conn.execute(
        "SELECT m.date, m.slot, m.status, d.name_en FROM meals m JOIN dishes d ON d.id = m.dish_id"
        " WHERE m.status != 'replaced' AND m.date BETWEEN ? AND ?"
        " ORDER BY m.date, m.slot DESC, m.position",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    meals: dict[tuple[str, str], tuple[str, list[str]]] = {}
    for day, slot, status, name in plan:
        meals.setdefault((day, slot), (status, []))[1].append(name)
    plan_lines = []
    for (day, slot), (status, names) in meals.items():
        weekday = date.fromisoformat(day).strftime("%a")
        plan_lines.append(f"{day} {weekday} {slot}: {', '.join(names)} ({status})")
    lines.append("<plan>\n" + _esc("\n".join(plan_lines)) + "\n</plan>")

    dishes = conn.execute(
        "SELECT name_en, name_ta FROM dishes WHERE active = 1 ORDER BY name_en"
    ).fetchall()
    lines.append(
        "<dishes>\n" + _esc("\n".join(f"{en} | {ta}" for en, ta in dishes)) + "\n</dishes>"
    )

    notes = actions.open_notes(conn, today)
    note_lines = "\n".join(f"{i} | {kind} | {body}" for i, kind, body in notes)
    lines.append("<open_notes>\n" + _esc(note_lines) + "\n</open_notes>")

    # B9 (8.9): bill ids for typed bill actions. No store or line text from a bill (G2).
    bill_lines = []
    for bill_id, purchased_on, total, n, state in conn.execute(
        "SELECT p.id, p.purchased_on, p.total,"
        " (SELECT count(*) FROM purchase_lines l WHERE l.purchase_id = p.id), p.state"
        " FROM purchases p WHERE p.deleted = 0 AND p.state IN ('applied', 'valid', 'invalid')"
        " ORDER BY p.id DESC LIMIT ?",
        (BILLS_SHOWN,),
    ):
        when = str(purchased_on)[:10] if purchased_on else "no date"
        amount = f"{float(total):.2f}" if total is not None else "no total"
        status = "needs a look" if state == "invalid" else "saved"
        bill_lines.append(f"{bill_id} | {when} | {amount} | {n} lines | {status}")
    lines.append("<bills>\n" + _esc("\n".join(bill_lines)) + "\n</bills>")

    if earlier is not None:
        lines.append(
            "<earlier_turns>\nhousehold: "
            + _esc(earlier.last_text)
            + "\nbot: "
            + _esc(earlier.question)
            + "\n</earlier_turns>"
        )
    lines.append("<message>\n" + _esc(text) + "\n</message>")
    return "\n".join(lines)


def tool_blocks(message: Any) -> tuple[list[Any], str | None]:
    """The reply's tool_use blocks and its stop reason."""
    blocks = [b for b in message.content if getattr(b, "type", None) == "tool_use"]
    return blocks, getattr(message, "stop_reason", None)


def read_reply(blocks: list[Any], stop: str | None) -> tuple[Any, list[Any]]:
    """The first `choose_action` input and at most one more (8.2 steps 3 and 4). Raises
    `Rejected` for max_tokens, a refusal, no tool call, or a first block that isn't the tool.
    Shared by `Intent` and the E1 eval step, so the eval reads the model as prod does."""
    if stop == "max_tokens":
        raise Rejected("max_tokens")
    if stop == "refusal":
        raise Rejected("refusal")
    if not blocks:
        raise Rejected("no_tool_call")
    mine = [b for b in blocks if getattr(b, "name", None) == TOOL_NAME]
    if not mine or getattr(blocks[0], "name", None) != TOOL_NAME:
        raise Rejected("unknown_action")
    return getattr(mine[0], "input", None), mine[1:2]


class Intent:
    def __init__(
        self,
        db_path: Path,
        llm: LLM | None,
        client: TelegramClient,
        *,
        handlers: Mapping[str, Handler] | None = None,
        commands: Reads | None = None,
        reports: report.Reports | None = None,
    ) -> None:
        self.db_path = db_path
        self.llm = llm
        self.client = client
        self.handlers: dict[str, Handler] = dict(handlers or {})
        unknown = set(self.handlers) - set(ACTIONS)
        if unknown:
            raise ValueError(f"handlers for unknown actions: {sorted(unknown)}")
        self._pending: dict[str, _Pending] = {}
        self.commands = commands
        self.reports = reports
        # Model down, said once (B4, 8.5): when each role was last told; in memory only.
        self._down_told: dict[str, datetime] = {}

    # ------------------------------------------------------------------ the handler

    async def on_text(self, incoming: Incoming) -> None:
        role = incoming.user.role
        today = message_day(incoming)
        pending = self._pending.get(role)
        if pending is not None and clock.now() - pending.at > PENDING_FOR:
            pending = None
            del self._pending[role]
        outcome = _Outcome(action=ACTION_UNCLEAR)
        if self.reports is not None and report.is_tap(incoming):
            # The button under the chat (M5, 11.8): like a command, no run, no call, no guard.
            self._pending.pop(role, None)
            outcome.action = report.ACTION
            try:
                await self.reports.on_tap(incoming)
                outcome.fields_ok = True
            finally:
                self._record(incoming, outcome)
            return
        command = parse_command(incoming.text) if self.commands is not None else None
        if command is not None and self.commands is not None:
            # Slash commands never reach the model (B4, 8.5): no run, no call, no guard.
            self._pending.pop(role, None)
            try:
                result = await self.commands.run_command(incoming, *command)
                outcome.action, outcome.fields_ok = result.action, result.fields_ok
            finally:
                self._record(incoming, outcome)
            return
        run_id: int | None = None
        try:
            if self.llm is None:
                outcome.action = ACTION_MODEL_UNAVAILABLE
                outcome.run_outcome = "cap"
                await self._model_down(incoming)
                return
            if self._loop_guard():
                outcome.action = ACTION_LOOP_GUARD
                await self._model_down(incoming)
                return
            run_id = self.llm.start_run(RUN_KIND)
            await self._decide(self.llm, incoming, today, pending, run_id, outcome)
        except BaseException:
            outcome.run_outcome = "error"
            raise
        finally:
            if run_id is not None and self.llm is not None:
                outcome.cost_usd = self._run_spent(run_id)
                self.llm.end_run(run_id, outcome.run_outcome)
            self._record(incoming, outcome)

    async def _decide(
        self,
        llm: LLM,
        incoming: Incoming,
        today: date,
        pending: _Pending | None,
        run_id: int,
        outcome: _Outcome,
    ) -> None:
        conn = db.connect(self.db_path)
        try:
            context = build_context(conn, incoming.text, today, pending)
        finally:
            conn.close()
        try:
            result = await asyncio.to_thread(
                llm.call,
                purpose=PURPOSE,
                run_id=run_id,
                prompt=PROMPT,
                messages=[{"role": "user", "content": context}],
                tools=[TOOL],
                tool_choice={"type": "auto"},
            )
        except CapExceeded:
            outcome.action, outcome.run_outcome = ACTION_MODEL_UNAVAILABLE, "cap"
            await self._model_down(incoming)
            return
        except LLMError as exc:
            log.warning("bot intent call failed: %s", type(exc).__name__)
            outcome.action, outcome.run_outcome = ACTION_MODEL_ERROR, "error"
            await self._model_down(incoming)
            return
        self._down_told.clear()  # the model is back, for both roles (8.5)

        blocks, stop = tool_blocks(result.message)
        try:
            first, rest = self._read_reply(blocks, stop, outcome)
            conn = db.connect(self.db_path)
            try:
                choice = actions.validate(conn, first, today=today)
                second = self._second(conn, rest, today)
            finally:
                conn.close()
        except Rejected as rejected:
            log.info("bot intent rejected: %s", rejected.reason)
            outcome.run_outcome = "rejected"
            turn = self._unclear_turn(incoming, pending, outcome)
            reply = (
                CAPABILITIES
                if turn >= HELP_AFTER
                else _CLARIFY_BY_REASON.get(rejected.reason, CLARIFY)
            )
            await self._ask(incoming, reply, turn)
            return

        outcome.fields_ok = True
        if choice.action == "unclear":
            turn = self._unclear_turn(incoming, pending, outcome)
            question = clean_question(choice.fields["question"]) or CLARIFY
            await self._ask(incoming, CAPABILITIES if turn >= HELP_AFTER else question, turn)
            return

        self._pending.pop(incoming.user.role, None)
        if choice.action == "help":
            await self._send(incoming, CAPABILITIES)
        elif choice.action == "out_of_scope":
            await self._send(incoming, f"{CANT_YET} {CAPABILITIES}")
        else:
            handler = self.handlers.get(choice.action)
            if handler is None:
                await self._send(incoming, NOT_YET)
            else:
                token = _CURRENT_RUN.set(run_id)
                try:
                    result_h = await handler(incoming, choice)
                finally:
                    _CURRENT_RUN.reset(token)
                if result_h is not None and result_h.rules_refused:
                    outcome.rules_refused = True
        if second is not None:
            await self._ask(incoming, second, 0)

    # ------------------------------------------------------------------ reading the reply

    def _read_reply(
        self, blocks: list[Any], stop: str | None, outcome: _Outcome
    ) -> tuple[Any, list[Any]]:
        """First choose_action input and the rest; sets the event's action and model_ok."""
        first, rest = read_reply(blocks, stop)
        named = first.get("action") if isinstance(first, dict) else None
        if isinstance(named, str):
            named = named.strip().lower()  # as validate reads it (enum casing isn't guaranteed)
        if isinstance(named, str) and named in ACTIONS:
            outcome.action, outcome.model_ok = named, True
        else:
            outcome.action = ACTION_INVALID
        return first, rest

    def _second(self, conn: sqlite3.Connection, rest: list[Any], today: date) -> str | None:
        if not rest:
            return None
        try:
            choice = actions.validate(conn, getattr(rest[0], "input", None), today=today)
        except Rejected:
            return ONE_AT_A_TIME
        if choice.action in ("help", "out_of_scope", "unclear"):
            return None
        return f"And {actions.follow_up_phrase(choice, today)} too?"

    # ------------------------------------------------------------------ clarify turns

    def _unclear_turn(self, incoming: Incoming, pending: _Pending | None, outcome: _Outcome) -> int:
        turn = (pending.turns if pending is not None else 0) + 1
        outcome.clarify_turn = turn
        return turn

    async def _ask(self, incoming: Incoming, question: str, turn: int) -> None:
        """Send a question and keep it pending for this role (the count restarts after help)."""
        role = incoming.user.role
        if turn >= HELP_AFTER:
            self._pending.pop(role, None)
        else:
            self._pending[role] = _Pending(question, incoming.text, clock.now(), turn)
        await self._send(incoming, question)

    # ------------------------------------------------------------------ model down (B4)

    async def _model_down(self, incoming: Incoming) -> None:
        """Say MODEL_DOWN once per role per outage, again after MODEL_DOWN_AGAIN (8.5)."""
        role, now = incoming.user.role, clock.now()
        last = self._down_told.get(role)
        if last is not None and now - last < MODEL_DOWN_AGAIN:
            return
        self._down_told[role] = now
        await self._send(incoming, MODEL_DOWN)

    def _loop_guard(self) -> bool:
        """True when 50 bot model calls were made in the last hour (G10); raises bot_loop."""
        conn = db.connect(self.db_path)
        try:
            if alerts.bot_calls_last_hour(conn) < alerts.BOT_LOOP_LIMIT:
                return False
            with conn:
                alerts.raise_alert(conn, alerts.BOT_LOOP, alerts.fixed_message(alerts.BOT_LOOP))
            log.warning("bot loop guard: model call refused")
            return True
        finally:
            conn.close()

    # ------------------------------------------------------------------ io

    async def _send(self, incoming: Incoming, text: str) -> None:
        await self.client.send_message(incoming.user.chat_id, text)

    def _run_spent(self, run_id: int) -> float:
        conn = db.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT coalesce(sum(cost_usd), 0) FROM llm_calls WHERE run_id = ?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
        return float(row[0])

    def _record(self, incoming: Incoming, outcome: _Outcome) -> None:
        now = clock.now()
        conn = db.connect(self.db_path)
        try:
            with conn:
                events.record(
                    conn,
                    {
                        "event_id": str(uuid.uuid4()),
                        "type": "bot_message",
                        "device_role": "household",
                        "app_version": __version__,
                        "device_ts": now.isoformat(timespec="milliseconds"),
                        "payload": {
                            "message_id": incoming.bot_message_id,
                            "user_role": incoming.user.role,
                            "action": outcome.action,
                            "fields_ok": outcome.fields_ok,
                            "model_ok": outcome.model_ok,
                            "clarify_turn": outcome.clarify_turn,
                            "cost_usd": round(outcome.cost_usd, 6),
                            "rules_refused": outcome.rules_refused,
                        },
                    },
                )
        finally:
            conn.close()
