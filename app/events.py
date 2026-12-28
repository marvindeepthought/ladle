"""The event store: one schema per event type, validation and insert (issue F2).

prd 8.1 lists the 21 event types and their fields, prd 8.2 the context on every event, and
tech-design 4 and 5 the `events` table (created by `migrations/002_events.sql`, append-only).

Two ways in:

- Server code calls `record(conn, raw)` inside the transaction that makes the change, so the
  change and its event are stored together or not at all (tech-design 5). `record` never
  commits.
- The kitchen posts a batch to `POST /events` (app/main.py). Only the types prd 8.1 marks
  "Written by: kitchen" are accepted there, with device_role `kitchen` (`validate_kitchen`).

An event is a JSON object:

    {"event_id": "<UUID>", "type": "<one of EVENT_TYPES>", "device_role": "kitchen" |
     "household" | "system", "app_version": "...", "device_ts": "<ISO 8601 with offset>",
     "device_id": "..." (optional), "payload": {<the fields prd 8.1 lists for the type>}}

`server_ts` is set here, never taken from the caller. A repeated event_id is stored once.

Privacy (prd 8.6): every field is typed, unknown fields are refused, and text fields are short
codes (`Code`) except client_error's message and the planner reason, which are capped. Free
text such as notes and bot messages never goes in an event; error messages here name the
field and the problem, never the value.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
)

from app import clock


class EventError(ValueError):
    """The event is not valid; the message names the field and problem, never its value."""


# --- field types ------------------------------------------------------------------------


def _check_date(value: str) -> str:
    date.fromisoformat(value)
    return value


def _check_ts(value: str) -> str:
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("timestamp needs a UTC offset")
    return value


# A short machine code: lower case letters, digits, _ : . - (no spaces, so no free text).
Code = Annotated[
    StrictStr, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z0-9_:.\-]+$")
]
IsoDate = Annotated[
    StrictStr, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_check_date)
]
# One shape only (V1): YYYY-MM-DDTHH:MM:SS[.fraction] then Z or +HH:MM. SQLite's datetime(),
# which the analytics views use, reads exactly this; looser forms Python accepts (+0530, basic
# format, hour only) would read as NULL there and drop out of the views unseen.
IsoTimestamp = Annotated[
    StrictStr,
    StringConstraints(
        max_length=40,
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$",
    ),
    AfterValidator(_check_ts),
]
Count = Annotated[StrictInt, Field(ge=0)]
Id = Annotated[StrictInt, Field(ge=0)]
Usd = Annotated[StrictInt | StrictFloat, Field(ge=0, allow_inf_nan=False)]
Score = Annotated[StrictInt | StrictFloat, Field(allow_inf_nan=False)]
Slot = Literal["lunch", "dinner"]
UserRole = Literal["k", "w"]  # prd 8.6: events carry k or w, never a name or Telegram ID
DeviceRole = Literal["kitchen", "household", "system"]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- payloads, prd 8.1 ------------------------------------------------------------------


class Heartbeat(_Payload):
    cache_age_s: Count
    online: StrictBool


class AudioPlay(_Payload):
    dish_id: Id
    slot: Slot


class MealShown(_Payload):
    date: IsoDate
    slot: Slot
    dish_ids: list[Id]
    plan_version: Count
    from_cache: StrictBool


class PlanCandidate(_Payload):
    dish_id: Id
    score: Score


class PlanSlot(_Payload):
    date: IsoDate
    slot: Slot
    candidates: list[PlanCandidate]
    chosen: list[Id]
    reason: Annotated[StrictStr, StringConstraints(max_length=300)] | None
    rule_failures: list[Code]
    retries: Count
    relaxations: list[Code]
    filled_by_code: StrictBool


class PlanGenerated(_Payload):
    job: Code
    plan_version: Count
    slots: list[PlanSlot]


class MealSwapped(_Payload):
    date: IsoDate
    slot: Slot
    from_dish: Id
    to_dish: Id
    offered_rank: Count | None
    via: Code


class MealStatusSet(_Payload):
    date: IsoDate
    slot: Slot
    status: Code
    changed_by: UserRole
    previous_status: Code | None
    via: Code
    # prd 4.2 and 8.5: what the household reports was cooked instead (status = changed).
    actual_dish: Id | None = None


class ToldCookAnswered(_Payload):
    date: IsoDate
    answer: Literal["yes", "no"]
    previous_answer: Literal["yes", "no"] | None
    via: Literal["button", "typed", "backfill"]


class DaySkipped(_Payload):
    date: IsoDate
    reason: Code


class NoteEvent(_Payload):
    note_id: Id
    parsed_type: Code


class BillUploaded(_Payload):
    purchase_id: Id
    size_kb: Count


class IntakeExtracted(_Payload):
    purchase_id: Id
    source: Code
    lines: Count
    total_ok: StrictBool
    dupe: StrictBool


class IntakeDecided(_Payload):
    purchase_id: Id
    how: Literal["looks_right", "save_anyway", "discard", "auto_24h"]


class LineCorrected(_Payload):
    purchase_id: Id
    line_id: Id
    field: Code
    old: (
        Annotated[StrictStr, StringConstraints(max_length=80)]
        | StrictInt
        | Annotated[StrictFloat, Field(allow_inf_nan=False)]
        | None
    )
    new: (
        Annotated[StrictStr, StringConstraints(max_length=80)]
        | StrictInt
        | Annotated[StrictFloat, Field(allow_inf_nan=False)]
        | None
    )


class CaptureRun(_Payload):
    account_label: Code  # "blinkit-a", never a username (prd 8.6)
    outcome: Code
    steps: Count
    orders_seen: Count
    orders_saved: Count
    cost_usd: Usd


class ClientError(_Payload):
    message: Annotated[StrictStr, StringConstraints(min_length=1, max_length=300)]
    load_ms: Count | None
    line: Count | None = None  # M5: the line in the page; an older page sends none


class BotMessage(_Payload):
    message_id: Id
    user_role: UserRole
    action: Code
    fields_ok: StrictBool
    model_ok: StrictBool
    clarify_turn: Count
    cost_usd: Usd
    rules_refused: StrictBool = False


class BotProposal(_Payload):
    proposal_id: Code
    action: Code
    row_version: Count | None
    outcome: Literal["confirmed", "cancelled", "expired", "stale", "late_declined"]


class BotPush(_Payload):
    kind: Literal["fallback", "alert", "told_cook_question", "mirror", "cost_weekly"]
    job_run_id: Id | None
    delivered: StrictBool
    # prd 8.1 and 8.3 (V1): the recipient, one event per recipient, so unprompted messages
    # can be counted per person. Optional: a push written without it counts under NULL.
    user_role: UserRole | None = None


class ProblemReport(_Payload):
    """M5, tech-design 11.8: codes, times and the release, never what anyone typed."""

    release: Annotated[
        StrictStr, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    ]
    last_actions: Annotated[list[Code], Field(max_length=5)]
    kitchen_seen_at: IsoTimestamp | None
    open_alerts: list[Code]


PAYLOADS: dict[str, type[_Payload]] = {
    "heartbeat": Heartbeat,
    "audio_play": AudioPlay,
    "meal_shown": MealShown,
    "plan_generated": PlanGenerated,
    "meal_swapped": MealSwapped,
    "meal_status_set": MealStatusSet,
    "told_cook_answered": ToldCookAnswered,
    "day_skipped": DaySkipped,
    "note_added": NoteEvent,
    "note_cancelled": NoteEvent,
    "bill_uploaded": BillUploaded,
    "intake_extracted": IntakeExtracted,
    "intake_confirmed": IntakeDecided,
    "intake_discarded": IntakeDecided,
    "line_corrected": LineCorrected,
    "capture_run": CaptureRun,
    "client_error": ClientError,
    "bot_message": BotMessage,
    "bot_proposal": BotProposal,
    "bot_push": BotPush,
    "problem_report": ProblemReport,
}

EVENT_TYPES: frozenset[str] = frozenset(PAYLOADS)

# prd 8.1 "Written by: kitchen". Every other type is written by the server only.
KITCHEN_TYPES: frozenset[str] = frozenset({"heartbeat", "audio_play", "meal_shown", "client_error"})


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: StrictStr
    type: StrictStr
    device_role: DeviceRole
    app_version: Annotated[
        StrictStr, StringConstraints(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_.+\-]+$")
    ]
    device_ts: IsoTimestamp
    device_id: Code | None = None
    payload: dict[str, Any]


@dataclass(frozen=True)
class Event:
    """A validated event, ready to insert."""

    event_id: str
    type: str
    device_role: str
    app_version: str
    device_ts: str
    device_id: str | None
    payload: _Payload


def _describe(exc: ValidationError, prefix: str = "") -> str:
    """Field paths and error kinds only; pydantic's own message can echo the input."""
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        where = ".".join(str(p) for p in err["loc"]) or "event"
        parts.append(f"{prefix}{where}: {err['type']}")
    return "; ".join(parts)


def validate(raw: Any) -> Event:
    """Check one event against its context fields and its type's schema; raise EventError."""
    if not isinstance(raw, dict):
        raise EventError("event: must be a JSON object")
    try:
        env = _Envelope.model_validate(raw)
    except ValidationError as exc:
        raise EventError(_describe(exc)) from None
    try:
        event_id = str(uuid.UUID(env.event_id))
    except ValueError:
        raise EventError("event_id: not a UUID") from None
    schema = PAYLOADS.get(env.type)
    if schema is None:
        raise EventError("type: unknown event type")
    try:
        payload = schema.model_validate(env.payload)
    except ValidationError as exc:
        raise EventError(_describe(exc, "payload.")) from None
    return Event(
        event_id=event_id,
        type=env.type,
        device_role=env.device_role,
        app_version=env.app_version,
        device_ts=env.device_ts,
        device_id=env.device_id,
        payload=payload,
    )


def validate_kitchen(raw: Any) -> Event:
    """`validate`, plus: only kitchen-written types, sent with device_role `kitchen`."""
    event = validate(raw)
    if event.type not in KITCHEN_TYPES:
        raise EventError("type: not an event the kitchen may send")
    if event.device_role != "kitchen":
        raise EventError("device_role: must be kitchen")
    return event


def insert(conn: sqlite3.Connection, event: Event) -> bool:
    """Insert a validated event; True if stored, False if its event_id is already stored.

    Does not commit: the caller owns the transaction.
    """
    online = event.payload.online if isinstance(event.payload, Heartbeat) else None
    cursor = conn.execute(
        "INSERT INTO events (event_id, type, payload, device_role, device_id, app_version, "
        "online, device_ts, server_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (event_id) DO NOTHING",
        (
            event.event_id,
            event.type,
            json.dumps(event.payload.model_dump(mode="json"), separators=(",", ":")),
            event.device_role,
            event.device_id,
            event.app_version,
            None if online is None else int(online),
            event.device_ts,
            clock.now().isoformat(timespec="milliseconds"),
        ),
    )
    return cursor.rowcount == 1


def record(conn: sqlite3.Connection, raw: Any) -> bool:
    """Validate and insert one event (the server path); see `insert`. Never commits."""
    return insert(conn, validate(raw))
