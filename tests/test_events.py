"""Unit tests for app/events.py and POST /events (F2). Synthetic events, temp DB, no network."""

from __future__ import annotations

import copy
import json
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import db, events
from app.main import MAX_EVENTS_PER_BATCH, app, require_kitchen

# One valid payload per type (prd 8.1). A test fails if a type has no sample here.
SAMPLES: dict[str, dict[str, Any]] = {
    "heartbeat": {"cache_age_s": 0, "online": False},
    "audio_play": {"dish_id": 4, "slot": "dinner"},
    "meal_shown": {
        "date": "2026-12-14",
        "slot": "lunch",
        "dish_ids": [1, 2],
        "plan_version": 3,
        "from_cache": True,
    },
    "plan_generated": {
        "job": "week_plan",
        "plan_version": 3,
        "slots": [
            {
                "date": "2026-12-14",
                "slot": "lunch",
                "candidates": [{"dish_id": 1, "score": 0.8}, {"dish_id": 2, "score": 1}],
                "chosen": [1],
                "reason": "uses the beans before they expire",
                "rule_failures": ["repeat_gap"],
                "retries": 1,
                "relaxations": [],
                "filled_by_code": False,
            }
        ],
    },
    "meal_swapped": {
        "date": "2026-12-15",
        "slot": "dinner",
        "from_dish": 1,
        "to_dish": 2,
        "offered_rank": None,
        "via": "bot",
    },
    "meal_status_set": {
        "date": "2026-12-15",
        "slot": "lunch",
        "status": "changed",
        "changed_by": "w",
        "previous_status": None,
        "via": "bot",
    },
    "told_cook_answered": {
        "date": "2026-12-15",
        "answer": "no",
        "previous_answer": None,
        "via": "backfill",
    },
    "day_skipped": {"date": "2026-12-16", "reason": "eating_out"},
    "note_added": {"note_id": 5, "parsed_type": "use_soon"},
    "note_cancelled": {"note_id": 5, "parsed_type": "use_soon"},
    "bill_uploaded": {"purchase_id": 9, "size_kb": 310},
    "intake_extracted": {
        "purchase_id": 9,
        "source": "bill_photo",
        "lines": 14,
        "total_ok": True,
        "dupe": False,
    },
    "intake_confirmed": {"purchase_id": 9, "how": "looks_right"},
    "intake_discarded": {"purchase_id": 9, "how": "auto_24h"},
    "line_corrected": {"purchase_id": 9, "line_id": 2, "field": "qty", "old": 1, "new": 0.5},
    "capture_run": {
        "account_label": "blinkit-a",
        "outcome": "ok",
        "steps": 40,
        "orders_seen": 3,
        "orders_saved": 2,
        "cost_usd": 0.31,
    },
    "client_error": {"message": "TypeError in render", "load_ms": None},
    "problem_report": {
        "release": "deployment-01ABC",
        "last_actions": ["show_plan", "swap_meal"],
        "kitchen_seen_at": None,
        "open_alerts": ["job_failed:week_plan"],
    },
    "bot_message": {
        "message_id": 77,
        "user_role": "k",
        "action": "swap_meal",
        "fields_ok": True,
        "model_ok": True,
        "clarify_turn": 0,
        "cost_usd": 0.004,
    },
    "bot_proposal": {
        "proposal_id": "p_3f9a",
        "action": "swap_meal",
        "row_version": 2,
        "outcome": "confirmed",
    },
    "bot_push": {"kind": "told_cook_question", "job_run_id": None, "delivered": True},
}


def _event(event_type: str = "heartbeat", **overrides: Any) -> dict[str, Any]:
    role = "kitchen" if event_type in events.KITCHEN_TYPES else "system"
    raw: dict[str, Any] = {
        "event_id": str(uuid.uuid4()),
        "type": event_type,
        "device_role": role,
        "app_version": "0.1.0",
        "device_ts": "2026-12-14T09:30:00+05:30",
        "payload": copy.deepcopy(SAMPLES[event_type]),
    }
    raw.update(overrides)
    return raw


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    c = db.connect(path)
    yield c
    c.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv(db.DB_ENV, str(tmp_path / "ladle.db"))
    app.dependency_overrides[require_kitchen] = lambda: None
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


# --- schemas ----------------------------------------------------------------------------


def test_every_type_has_a_sample_and_it_validates() -> None:
    assert set(SAMPLES) == events.EVENT_TYPES
    assert len(events.EVENT_TYPES) == 21
    for event_type in SAMPLES:
        assert events.validate(_event(event_type)).type == event_type


def test_kitchen_types_are_the_four_in_prd() -> None:
    assert {"heartbeat", "audio_play", "meal_shown", "client_error"} == events.KITCHEN_TYPES


@pytest.mark.parametrize("event_type", sorted(SAMPLES))
def test_unknown_payload_field_rejected(event_type: str) -> None:
    raw = _event(event_type)
    raw["payload"]["phone"] = "synthetic"
    with pytest.raises(events.EventError, match="phone"):
        events.validate(raw)


@pytest.mark.parametrize(
    ("event_type", "field", "value"),
    [
        ("heartbeat", "cache_age_s", "12"),  # a string is not an int
        ("heartbeat", "online", 1),  # an int is not a bool
        ("heartbeat", "cache_age_s", -1),
        ("audio_play", "slot", "breakfast"),
        ("meal_shown", "date", "14/12/2026"),
        ("meal_shown", "date", "2026-02-30"),
        ("day_skipped", "reason", "went to see a friend"),  # free text, not a code
        ("bot_message", "user_role", "Kirushanth"),  # roles only, never names
        ("capture_run", "account_label", "Blinkit A"),  # labels only, never a login
        ("client_error", "message", "x" * 301),
        ("told_cook_answered", "via", "sms"),
        ("bot_message", "cost_usd", float("inf")),
        ("bot_message", "cost_usd", float("nan")),
        ("capture_run", "cost_usd", float("inf")),
        ("line_corrected", "new", float("nan")),
    ],
)
def test_bad_payload_value_rejected(event_type: str, field: str, value: Any) -> None:
    raw = _event(event_type)
    raw["payload"][field] = value
    with pytest.raises(events.EventError, match=field):
        events.validate(raw)


def test_error_message_never_echoes_the_value() -> None:
    raw = _event("day_skipped")
    raw["payload"]["reason"] = "SYNTHETIC-SECRET-VALUE"
    with pytest.raises(events.EventError) as info:
        events.validate(raw)
    assert "SYNTHETIC-SECRET-VALUE" not in str(info.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("device_ts", "2026-12-14T09:30:00"),  # no UTC offset
        ("device_ts", "yesterday"),
        ("device_ts", "2026-12-14T09:30:00+0530"),  # SQLite reads this as NULL (V1)
        ("device_ts", "20261214T093000+05:30"),  # basic format
        ("device_ts", "2026-12-14T09+05:30"),  # hour only
        ("device_role", "admin"),
        ("app_version", ""),
        ("app_version", "1.0 beta"),
        ("device_id", "Kitchen Phone"),
        ("payload", []),
    ],
)
def test_bad_context_value_rejected(field: str, value: Any) -> None:
    with pytest.raises(events.EventError, match=field):
        events.validate(_event("heartbeat", **{field: value}))


def test_unknown_context_field_rejected() -> None:
    with pytest.raises(events.EventError, match="server_ts"):
        events.validate(_event("heartbeat", server_ts="2026-12-14T09:30:00+00:00"))


def test_not_an_object_rejected() -> None:
    with pytest.raises(events.EventError):
        events.validate(["heartbeat"])


def test_validate_kitchen_refuses_server_types_and_roles() -> None:
    with pytest.raises(events.EventError, match="type"):
        events.validate_kitchen(_event("told_cook_answered", device_role="kitchen"))
    with pytest.raises(events.EventError, match="device_role"):
        events.validate_kitchen(_event("heartbeat", device_role="system"))


# --- storage ----------------------------------------------------------------------------


def test_event_id_is_canonical_so_case_does_not_dodge_dedupe(conn: sqlite3.Connection) -> None:
    raw = _event("heartbeat")
    upper = dict(raw, event_id=raw["event_id"].upper())
    assert events.record(conn, raw) is True
    assert events.record(conn, upper) is False
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_row_holds_payload_online_and_server_ts(conn: sqlite3.Connection) -> None:
    raw = _event("heartbeat", device_id="kitchen-1")
    events.record(conn, raw)
    row = conn.execute(
        "SELECT payload, online, device_id, server_ts, household_id FROM events"
    ).fetchone()
    assert json.loads(row[0]) == SAMPLES["heartbeat"]
    assert row[1] == 0
    assert row[2] == "kitchen-1"
    assert row[3].endswith("+00:00")
    assert row[4] == 1


def test_events_are_append_only(conn: sqlite3.Connection) -> None:
    events.record(conn, _event("heartbeat"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET type = 'audio_play'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM events")


def test_table_refuses_bad_payload_json(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO events (event_id, type, payload, device_role, app_version, device_ts,"
            " server_ts) VALUES ('x', 'heartbeat', '[1]', 'kitchen', '1', 't', 't')"
        )


# --- POST /events -----------------------------------------------------------------------


def test_events_route_declares_kitchen_role() -> None:
    from app.main import ROUTE_ROLES

    assert ROUTE_ROLES["/events"] == frozenset({"kitchen"})


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"events": {}}', b'{"events": [], "extra": 1}', b"{}"],
)
def test_bad_body_is_400(client: TestClient, body: bytes) -> None:
    response = client.post("/events", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 400


def test_empty_batch_is_ok(client: TestClient) -> None:
    response = client.post("/events", json={"events": []})
    assert response.status_code == 200
    assert response.json() == {"stored": 0, "duplicates": 0}


def test_too_many_events_is_413(client: TestClient) -> None:
    batch = [_event("heartbeat") for _ in range(MAX_EVENTS_PER_BATCH + 1)]
    assert client.post("/events", json={"events": batch}).status_code == 413


def test_too_big_body_is_413(client: TestClient) -> None:
    raw = _event("client_error")
    raw["payload"]["message"] = "x" * 300
    batch = [raw] * 2000  # about 0.8 MB
    assert client.post("/events", json={"events": batch}).status_code == 413


def test_400_names_the_index_not_the_value(client: TestClient) -> None:
    bad = _event("client_error")
    bad["payload"]["message"] = "y" * 400
    response = client.post("/events", json={"events": [_event("heartbeat"), bad]})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("events[1]: ")
    assert "yyy" not in detail


@pytest.mark.parametrize("score", [float("inf"), float("-inf"), float("nan")])
def test_non_finite_score_rejected(score: float) -> None:
    raw = _event("plan_generated")
    raw["payload"]["slots"][0]["candidates"][0]["score"] = score
    with pytest.raises(events.EventError, match="score"):
        events.validate(raw)


def test_meal_status_set_may_carry_actual_dish(conn: sqlite3.Connection) -> None:
    raw = _event("meal_status_set")
    raw["payload"]["actual_dish"] = 6
    assert events.record(conn, raw) is True


def test_chunked_body_over_cap_is_413(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"events": ['
        for _ in range(600):
            yield b'"' + b"x" * 1000 + b'",'
        yield b'""]}'

    response = client.post(
        "/events", content=chunks(), headers={"content-type": "application/json"}
    )
    assert response.status_code == 413


def test_bot_push_user_role_is_optional_k_or_w() -> None:
    """V1 (prd 8.1, 8.3): bot_push may name its recipient as k or w, nothing else."""
    for role in ("k", "w"):
        payload = {**SAMPLES["bot_push"], "user_role": role}
        assert events.validate(_event("bot_push", payload=payload)).payload.user_role == role
    assert events.validate(_event("bot_push")).payload.user_role is None
    bad = {**SAMPLES["bot_push"], "user_role": "x"}
    with pytest.raises(events.EventError, match="user_role"):
        events.validate(_event("bot_push", payload=bad))
