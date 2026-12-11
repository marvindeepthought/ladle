"""The bot's swap flow (issue B5; contract in tech-design 8.6).

`Swaps.handler` answers a `swap_meal` choice: a named dish that passes the hard rules becomes a
proposal (B3's framework, 8.4); one that fails gets the sentence naming the rule and up to 3
dishes that pass, as buttons (prd 4.2 "can't"); a preference alone gets one `swap_preference`
model call that picks up to 3 of the passing dishes; neither gets the top 3 by planner score.
Tapping an option (`s:` callback data) proposes that swap; `/swap` (`m:` data) picks a meal
with buttons and works with no model (prd 4.2).

The model only ever returns dish ids, checked against the candidates; every text the household
reads is written by code from catalog names. Logs carry exception types only.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import clock, db
from app import swap as core
from app.bot import actions
from app.bot.actions import Choice
from app.bot.intent import HandlerResult, current_run_id
from app.bot.poller import BotUser, Incoming
from app.bot.proposals import LATE_AFTER, OUT_OF_WINDOW, Proposals, long_day
from app.bot.replies import day_label
from app.bot.telegram import TelegramClient
from app.llm import LLM, CapExceeded, LLMError
from app.rules import Context

log = logging.getLogger(__name__)

PURPOSE = "swap_preference"
PROMPT = "swap_preference"
PREFERENCE_MAX = 200
COMMAND_SLOTS = 4  # /swap offers the next 4 meals
DINNER_FROM_HOUR = 15  # IST: the kitchen's slot rule (8.3)

THESE_PASS = "These pass instead:"  # noqa: S105 (reply text, not a secret)
NOTHING_ELSE = "Nothing else passes for that meal."
WHICH_MEAL = "Which meal?"
NOTHING_TO_SWAP = "Nothing to swap in the next few days."

_SLOT_CODE = {"lunch": "l", "dinner": "d"}
_CODE_SLOT = {v: k for k, v in _SLOT_CODE.items()}
_OFFER = re.compile(r"^s:(\d{8})([ld]):(\d{1,9}):([1-3])$")
_MEAL = re.compile(r"^m:(\d{8})([ld])$")

OUTPUT_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {"dish_ids": {"type": "array", "items": {"type": "integer"}}},
        "required": ["dish_ids"],
        "additionalProperties": False,
    },
}


def nothing_passes(day: date, slot: str) -> str:
    return f"Nothing else passes for {long_day(day)} {slot}."


def _day_code(day: date, slot: str) -> str:
    return f"{day.strftime('%Y%m%d')}{_SLOT_CODE[slot]}"


def _parse_day(raw: str) -> date | None:
    try:
        return datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        return None


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


# ----------------------------------------------------------------------------- preference


def _answer_text(message: Any) -> str | None:
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", None) == "text":
            text = getattr(block, "text", None)
            return text if isinstance(text, str) else None
    return None


def preference_input(
    preference: str,
    day: date,
    slot: str,
    options: Sequence[core.Option],
    ctx: Context,
    current: int | None,
) -> str:
    """The one user message: a `<swap_data>` JSON block, escaped (8.6 Preference call)."""

    def name(dish_id: int | None) -> str | None:
        dish = ctx.dishes.get(dish_id) if dish_id is not None else None
        return dish.name_en if dish is not None else None

    data = {
        "date": day.isoformat(),
        "weekday": day.strftime("%A"),
        "slot": slot,
        "current": name(current),
        "preference": preference[:PREFERENCE_MAX],
        "candidates": [
            {
                "id": o.main,
                "name": name(o.main),
                "main_items": list(ctx.dishes[o.main].main_items),
                "side": name(o.side),
            }
            for o in options
        ],
    }
    return "<swap_data>\n" + _esc(json.dumps(data, ensure_ascii=False)) + "\n</swap_data>"


def pick_by_preference(
    call: Any,
    preference: str,
    day: date,
    slot: str,
    options: Sequence[core.Option],
    ctx: Context,
    *,
    current: int | None = None,
    fallback: bool = True,
) -> list[int]:
    """Up to 3 candidate ids the model picked for the preference, else the top 3 by score
    (with `fallback=False`, as the eval step calls it, a failed answer gives `[]` so a model
    failure is never scored as a model pick)."""
    top = [o.main for o in options[: core.OPTION_LIMIT]] if fallback else []
    allowed = {o.main for o in options}
    try:
        result = call(
            [
                {
                    "role": "user",
                    "content": preference_input(preference, day, slot, options, ctx, current),
                }
            ],
            output_format=OUTPUT_FORMAT,
        )
    except (CapExceeded, LLMError) as exc:
        log.info("swap preference call stopped: %s", type(exc).__name__)
        return top
    message = getattr(result, "message", result)
    if getattr(message, "stop_reason", None) in ("max_tokens", "refusal"):
        return top
    text = _answer_text(message)
    try:
        data = json.loads(text) if text is not None else None
    except ValueError:
        data = None
    ids = data.get("dish_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return top
    kept: list[int] = []
    for raw in ids:
        if isinstance(raw, bool) or not isinstance(raw, int):
            continue
        if raw in allowed and raw not in kept:
            kept.append(raw)
        if len(kept) == core.OPTION_LIMIT:
            break
    return kept or top


# ----------------------------------------------------------------------------- the flow


class Swaps:
    def __init__(
        self,
        db_path: Path,
        client: TelegramClient,
        proposals: Proposals,
        llm: LLM | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.client = client
        self.proposals = proposals
        self.llm = llm
        if "swap_meal" not in proposals.specs:
            proposals.register(core.SPEC)

    # ------------------------------------------------------------------ helpers

    def _slot(self, day: date, slot: str, today: date) -> core.Slot:
        conn = db.connect(self.db_path)
        try:
            return core.load_slot(conn, day, slot, today)
        finally:
            conn.close()

    def _buttons(self, s: core.Slot, options: Sequence[core.Option]) -> list[tuple[str, str]]:
        out = []
        for rank, o in enumerate(options[: core.OPTION_LIMIT], start=1):
            label = s.ctx.dishes[o.main].name_en
            if o.side is not None:
                label += f" + {s.ctx.dishes[o.side].name_en}"
            out.append((label, f"s:{_day_code(s.day, s.slot)}:{o.main}:{rank}"))
        return out

    async def _offer(
        self, chat_id: int, s: core.Slot, text: str, options: Sequence[core.Option]
    ) -> None:
        await self.client.send_buttons(chat_id, text, self._buttons(s, options))

    def _preference_picks(
        self, s: core.Slot, preference: str, options: Sequence[core.Option]
    ) -> list[core.Option]:
        run_id = current_run_id()
        llm = self.llm

        def call(messages: Any, output_format: Any = None, **_: Any) -> Any:
            if llm is None or run_id is None:
                raise CapExceeded("no model run for the swap preference call")
            return llm.call(
                purpose=PURPOSE,
                run_id=run_id,
                prompt=PROMPT,
                messages=messages,
                output_format=output_format,
            )

        ids = pick_by_preference(call, preference, s.day, s.slot, options, s.ctx, current=s.at(0))
        by_id = {o.main: o for o in options}
        return [by_id[i] for i in ids]

    # ------------------------------------------------------------------ the handler

    async def handler(self, incoming: Incoming, choice: Choice) -> HandlerResult | None:
        f = choice.fields
        day, slot = f["date"], f["slot"]
        today = incoming_day(incoming)
        chat = incoming.user.chat_id
        try:
            s = self._slot(day, slot, today)
        except core.SwapRefused as refused:
            await self.client.send_message(chat, refused.text)
            return None
        dish = f.get("dish")
        if dish is not None:
            try:
                option = core.named_option(s, int(dish))
            except core.SwapRefused as refused:
                if refused.code != "rules":
                    await self.client.send_message(chat, refused.text)
                    return None
                options = core.slot_options(s, exclude=[int(dish)])
                if options:
                    await self._offer(chat, s, f"{refused.text} {THESE_PASS}", options)
                else:
                    await self.client.send_message(chat, f"{refused.text} {NOTHING_ELSE}")
                return HandlerResult(rules_refused=True)
            await self._propose(incoming.user, s, option, None, incoming)
            return None
        preference = f.get("preference")
        if preference:
            pool = core.slot_options(s, limit=core.POOL_LIMIT)
            if not pool:
                await self.client.send_message(chat, nothing_passes(day, slot))
                return None
            picks = await asyncio.to_thread(self._preference_picks, s, str(preference), pool)
            await self._offer(chat, s, f"For {long_day(day)} {slot}, try:", picks)
            return None
        await self._offer_top(chat, s)
        return None

    async def _offer_top(self, chat: int, s: core.Slot) -> None:
        options = core.slot_options(s)
        if not options:
            await self.client.send_message(chat, nothing_passes(s.day, s.slot))
            return
        current = s.ctx.dishes.get(s.at(0) or -1)
        name = current.name_en if current is not None else "the current dish"
        await self._offer(chat, s, f"Swap {long_day(s.day)} {s.slot} ({name}) to:", options)

    async def _propose(
        self,
        user: BotUser,
        s: core.Slot,
        option: core.Option,
        rank: int | None,
        incoming: Incoming | None = None,
    ) -> None:
        late = (
            incoming is not None
            and incoming.sent_at is not None
            and clock.now() - incoming.sent_at > LATE_AFTER
        )
        await self.proposals.propose(user, "swap_meal", core.fields_for(s, option, rank), late=late)

    # ------------------------------------------------------------------ taps

    async def on_callback(self, user: BotUser, data: str) -> None:
        """Option taps (`s:`) and /swap meal picks (`m:`); anything else is ignored."""
        today = clock.now_ist().date()
        if (m := _OFFER.fullmatch(data or "")) is not None:
            day = _parse_day(m.group(1))
            if day is None:
                return
            slot, main, rank = _CODE_SLOT[m.group(2)], int(m.group(3)), int(m.group(4))
            if not _in_window(day, today):
                await self.client.send_message(user.chat_id, OUT_OF_WINDOW)
                return
            try:
                s = self._slot(day, slot, today)
                if main not in s.ctx.dishes or s.ctx.dishes[main].side:
                    return
                option = core.named_option(s, main)
            except core.SwapRefused as refused:
                await self.client.send_message(user.chat_id, refused.text)
                return
            await self._propose(user, s, option, rank)
            return
        if (m := _MEAL.fullmatch(data or "")) is not None:
            day = _parse_day(m.group(1))
            if day is None:
                return
            slot = _CODE_SLOT[m.group(2)]
            if not _in_window(day, today):
                await self.client.send_message(user.chat_id, OUT_OF_WINDOW)
                return
            try:
                s = self._slot(day, slot, today)
            except core.SwapRefused as refused:
                await self.client.send_message(user.chat_id, refused.text)
                return
            await self._offer_top(user.chat_id, s)

    # ------------------------------------------------------------------ /swap

    async def command(self, incoming: Incoming, args: str) -> None:
        """`/swap`: buttons for the next meals in the plan (no model, 8.6)."""
        now = clock.now_ist()
        today = now.date()
        slots: list[tuple[date, str]] = []
        conn = db.connect(self.db_path)
        try:
            day = today
            while len(slots) < COMMAND_SLOTS and day <= today + timedelta(days=7):
                for slot in ("lunch", "dinner"):
                    if day == today and slot == "lunch" and now.hour >= DINNER_FROM_HOUR:
                        continue
                    if day.weekday() == 6 or core.slot_refusal(conn, day, slot) is not None:
                        continue
                    slots.append((day, slot))
                day += timedelta(days=1)
        finally:
            conn.close()
        slots = slots[:COMMAND_SLOTS]
        if not slots:
            await self.client.send_message(incoming.user.chat_id, NOTHING_TO_SWAP)
            return
        buttons = [(f"{day_label(d)[:3]} {s}", f"m:{_day_code(d, s)}") for d, s in slots]
        await self.client.send_buttons(incoming.user.chat_id, WHICH_MEAL, buttons)


def incoming_day(incoming: Incoming) -> date:
    """The message's IST day (B12: a late message reads from the day it was sent)."""
    at = incoming.sent_at if incoming.sent_at is not None else clock.now()
    return at.astimezone(clock.IST).date()


def _in_window(day: date, today: date) -> bool:
    return actions.in_window(actions.ACTIONS["swap_meal"], day, today)


__all__ = [
    "NOTHING_ELSE",
    "NOTHING_TO_SWAP",
    "OUTPUT_FORMAT",
    "PROMPT",
    "PURPOSE",
    "THESE_PASS",
    "WHICH_MEAL",
    "Swaps",
    "pick_by_preference",
    "preference_input",
]
