"""F2 event store (GitHub issue #11, specs/issues.md F2).

Criterion A1 (specs/prd.md 12): an event with an unknown type or missing context field is
rejected with 400; a repeated event_id is stored once.

Specs read: prd 8.1 (the 21 event types, who writes each, payload fields), prd 8.2 (context
on every event), tech-design 4 (`events` table), 5 (event store) and 8 (`POST /events`).

Interface contract (from the coordinator, names only):

    app/events.py  EVENT_TYPES: frozenset of the 21 type names in prd 8.1.
                   EventError(ValueError).
                   validate(raw: dict) -> object: raises EventError for an unknown type, a
                   missing context field (event_id as a UUID string, type, device_role,
                   app_version, device_ts) or a missing payload field for that type.
                   record(conn, raw) -> bool: validates and inserts into `events`; True if
                   stored, False if that event_id was already stored. It does not commit.
                   Event dict: {"event_id", "type", "device_role", "app_version",
                   "device_ts", "device_id" (optional), "payload": {...}}.
    POST /events   in app.main.app, body {"events": [...]}. Any invalid event -> 400 and
                   nothing from the batch stored. Valid -> 200 {"stored": n,
                   "duplicates": m}. Kitchen route: dependency app.main.require_kitchen
                   denies with 401 until K1; tests override it. Only kitchen-written types
                   (prd 8.1) with device_role "kitchen" are accepted over HTTP.
    Startup        LADLE_DB_PATH -> temp file; TestClient(app) as a context manager runs
                   the migrations, which create the `events` table.

Every event here is synthetic. Everything runs in-process on a temp DB; no network.
"""

from __future__ import annotations

import copy
import importlib
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"

# prd 8.1, one name per row ("note_added / note_cancelled" and
# "intake_confirmed / intake_discarded" are two types each): 21 types since M5 (issue #139).
PRD_EVENT_TYPES = frozenset(
    {
        "heartbeat",
        "audio_play",
        "meal_shown",
        "plan_generated",
        "meal_swapped",
        "meal_status_set",
        "told_cook_answered",
        "day_skipped",
        "note_added",
        "note_cancelled",
        "bill_uploaded",
        "intake_extracted",
        "intake_confirmed",
        "intake_discarded",
        "line_corrected",
        "capture_run",
        "client_error",
        "problem_report",
        "bot_message",
        "bot_proposal",
        "bot_push",
    }
)

# prd 8.1 "Written by: kitchen", with a synthetic payload holding every listed field.
KITCHEN_PAYLOADS: dict[str, dict[str, Any]] = {
    "heartbeat": {"cache_age_s": 12, "online": True},
    "audio_play": {"dish_id": 3, "slot": "lunch"},
    "meal_shown": {
        "date": "2026-12-14",
        "slot": "dinner",
        "dish_ids": [3, 7],
        "plan_version": 1,
        "from_cache": False,
    },
    "client_error": {"message": "synthetic test error", "load_ms": 840},
}

CONTEXT_FIELDS = ("event_id", "type", "device_role", "app_version", "device_ts")


def _event(event_type: str = "heartbeat", **overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event_id": str(uuid.uuid4()),
        "type": event_type,
        "device_role": "kitchen",
        "app_version": "0.0.0-test",
        "device_ts": "2026-12-14T09:30:00+05:30",
        "device_id": "kitchen-test-1",
        "payload": copy.deepcopy(KITCHEN_PAYLOADS.get(event_type, {})),
    }
    event.update(overrides)
    return event


def _meal_swapped_event(**overrides: Any) -> dict[str, Any]:
    """A server-written event (prd 8.1 meal_swapped) with every listed field."""
    event: dict[str, Any] = {
        "event_id": str(uuid.uuid4()),
        "type": "meal_swapped",
        "device_role": "household",
        "app_version": "0.0.0-test",
        "device_ts": "2026-12-14T20:05:00+05:30",
        "payload": {
            "date": "2026-12-15",
            "slot": "lunch",
            "from_dish": 3,
            "to_dish": 7,
            "offered_rank": 1,
            "via": "bot",
        },
    }
    event.update(overrides)
    return event


def _fresh_app_module(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        return importlib.import_module("app.main")
    except ImportError as exc:
        pytest.fail(f"A1: cannot import app.main: {exc!r}")


def _events_module() -> Any:
    try:
        return importlib.import_module("app.events")
    except ImportError as exc:
        pytest.fail(f"A1: cannot import app.events (the event store, tech-design 5): {exc!r}")


def _require_kitchen(module: Any) -> Any:
    dep = getattr(module, "require_kitchen", None)
    assert dep is not None, "A1: app.main has no `require_kitchen` dependency for kitchen routes"
    return dep


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "ladle.db"


@pytest.fixture
def client(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A booted app on a temp DB, with kitchen auth overridden to allow."""
    from fastapi.testclient import TestClient

    module = _fresh_app_module(db_path, monkeypatch)
    app = module.app
    dep = _require_kitchen(module)
    app.dependency_overrides[dep] = lambda: None
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def migrated_conn(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    """A connection to a temp DB that the app's startup has migrated."""
    from fastapi.testclient import TestClient

    module = _fresh_app_module(db_path, monkeypatch)
    with TestClient(module.app):
        pass
    conn = sqlite3.connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def _rows(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM events")]
    finally:
        conn.close()


def _post(client: Any, events: list[dict[str, Any]]) -> Any:
    return client.post("/events", json={"events": events})


def _assert_rejected(response: Any, db_path: Path, why: str) -> None:
    assert response.status_code == 400, (
        f"A1: {why} answered {response.status_code}, expected 400: {response.text[:200]}"
    )
    assert _rows(db_path) == [], f"A1: {why}: the rejected batch still stored events"


# --- the event types --------------------------------------------------------------------


def test_A1_event_types_are_the_21_in_prd() -> None:
    events = _events_module()
    assert frozenset(events.EVENT_TYPES) == PRD_EVENT_TYPES, (
        "A1: EVENT_TYPES differs from prd 8.1: "
        f"missing {sorted(PRD_EVENT_TYPES - set(events.EVENT_TYPES))}, "
        f"extra {sorted(set(events.EVENT_TYPES) - PRD_EVENT_TYPES)}"
    )
    assert issubclass(events.EventError, ValueError), "A1: EventError must subclass ValueError"


# --- POST /events: accepted -------------------------------------------------------------


def test_A1_valid_kitchen_batch_is_stored(client: Any, db_path: Path) -> None:
    batch = [_event(t) for t in KITCHEN_PAYLOADS]
    del batch[0]["device_id"]  # device_id is optional
    response = _post(client, batch)
    assert response.status_code == 200, f"A1: valid batch answered {response.status_code}"
    assert response.json() == {"stored": len(batch), "duplicates": 0}

    rows = {r["event_id"]: r for r in _rows(db_path)}
    assert set(rows) == {e["event_id"] for e in batch}
    for event in batch:
        row = rows[event["event_id"]]
        assert row["type"] == event["type"]
        assert row["device_role"] == "kitchen"
        assert row["app_version"] == event["app_version"]
        assert row["device_ts"], "A1: device_ts not stored"
        assert row["server_ts"], "A1: server_ts not set by the server (prd 8.2)"


# --- POST /events: rejected -------------------------------------------------------------


def test_A1_unknown_type_rejected_400(client: Any, db_path: Path) -> None:
    good = _event("heartbeat")
    bad = _event("heartbeat", type="dish_liked")  # not in prd 8.1
    _assert_rejected(_post(client, [good, bad]), db_path, "an unknown event type")


@pytest.mark.parametrize("field", CONTEXT_FIELDS)
def test_A1_missing_context_field_rejected_400(client: Any, db_path: Path, field: str) -> None:
    good = _event("audio_play")
    bad = _event("heartbeat")
    del bad[field]
    _assert_rejected(_post(client, [good, bad]), db_path, f"an event missing `{field}`")


@pytest.mark.parametrize("value", ["", "not-a-uuid", "12345"])
def test_A1_event_id_not_uuid_rejected_400(client: Any, db_path: Path, value: str) -> None:
    _assert_rejected(
        _post(client, [_event("heartbeat", event_id=value)]),
        db_path,
        f"event_id {value!r} (not a UUID)",
    )


@pytest.mark.parametrize(
    ("event_type", "field"),
    [(t, f) for t, payload in KITCHEN_PAYLOADS.items() for f in payload],
)
def test_A1_missing_payload_field_rejected_400(
    client: Any, db_path: Path, event_type: str, field: str
) -> None:
    bad = _event(event_type)
    del bad["payload"][field]
    _assert_rejected(_post(client, [bad]), db_path, f"{event_type} missing payload `{field}`")


def test_A1_server_written_type_rejected_over_http(client: Any, db_path: Path) -> None:
    _assert_rejected(
        _post(client, [_meal_swapped_event(device_role="kitchen")]),
        db_path,
        "a server-written type (meal_swapped) sent over HTTP",
    )


@pytest.mark.parametrize("role", ["household", "system"])
def test_A1_non_kitchen_role_rejected_over_http(client: Any, db_path: Path, role: str) -> None:
    _assert_rejected(
        _post(client, [_event("heartbeat", device_role=role)]),
        db_path,
        f"device_role {role!r} over HTTP",
    )


def test_A1_events_route_needs_kitchen_auth(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the override, require_kitchen denies (401) and nothing is stored."""
    from fastapi.testclient import TestClient

    module = _fresh_app_module(db_path, monkeypatch)
    _require_kitchen(module)
    module.app.dependency_overrides.clear()
    with TestClient(module.app) as test_client:
        response = _post(test_client, [_event("heartbeat")])
    assert response.status_code == 401, f"A1: POST /events without auth: {response.status_code}"
    assert _rows(db_path) == []


# --- POST /events: duplicates -----------------------------------------------------------


def test_A1_repeated_event_id_in_one_batch_stored_once(client: Any, db_path: Path) -> None:
    event = _event("heartbeat")
    response = _post(client, [event, copy.deepcopy(event), _event("audio_play")])
    assert response.status_code == 200, f"A1: answered {response.status_code}"
    assert response.json() == {"stored": 2, "duplicates": 1}
    ids = [r["event_id"] for r in _rows(db_path)]
    assert ids.count(event["event_id"]) == 1, "A1: repeated event_id stored more than once"
    assert len(ids) == 2


def test_A1_repeated_event_id_across_requests_stored_once(client: Any, db_path: Path) -> None:
    event = _event("meal_shown")
    first = _post(client, [event])
    assert first.status_code == 200
    assert first.json() == {"stored": 1, "duplicates": 0}

    second = _post(client, [copy.deepcopy(event)])
    assert second.status_code == 200, "A1: a resent event (reconnect) must not fail the batch"
    assert second.json() == {"stored": 0, "duplicates": 1}

    rows = _rows(db_path)
    assert [r["event_id"] for r in rows] == [event["event_id"]]


# --- record() and validate(): the server path -------------------------------------------


def test_A1_validate_rejects_unknown_type() -> None:
    events = _events_module()
    with pytest.raises(events.EventError):
        events.validate(_event("heartbeat", type="dish_liked"))


@pytest.mark.parametrize("field", CONTEXT_FIELDS)
def test_A1_validate_rejects_missing_context_field(field: str) -> None:
    events = _events_module()
    raw = _meal_swapped_event()
    del raw[field]
    with pytest.raises(events.EventError):
        events.validate(raw)


def test_A1_validate_rejects_missing_server_payload_field() -> None:
    events = _events_module()
    raw = _meal_swapped_event()
    del raw["payload"]["to_dish"]
    with pytest.raises(events.EventError):
        events.validate(raw)


def test_A1_record_rejects_invalid_and_stores_nothing(
    migrated_conn: sqlite3.Connection,
) -> None:
    events = _events_module()
    bad: list[Callable[[dict[str, Any]], None]] = [
        lambda e: e.update(type="dish_liked"),
        lambda e: e.pop("device_role"),
        lambda e: e.pop("event_id"),
    ]
    for mutate in bad:
        raw = _meal_swapped_event()
        mutate(raw)
        with pytest.raises(events.EventError):
            events.record(migrated_conn, raw)
    assert migrated_conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_A1_record_stores_server_event_once(
    db_path: Path, migrated_conn: sqlite3.Connection
) -> None:
    events = _events_module()
    raw = _meal_swapped_event()
    assert events.record(migrated_conn, raw) is True, "A1: first record() must return True"
    assert events.record(migrated_conn, copy.deepcopy(raw)) is False, (
        "A1: record() of a stored event_id must return False"
    )
    migrated_conn.commit()

    rows = _rows(db_path)
    assert [r["event_id"] for r in rows] == [raw["event_id"]], "A1: event_id stored more than once"
    assert rows[0]["type"] == "meal_swapped"
    assert rows[0]["server_ts"], "A1: server_ts not set (prd 8.2)"


def test_A1_record_does_not_commit(db_path: Path, migrated_conn: sqlite3.Connection) -> None:
    """Server callers write the event in their own transaction (tech-design 5)."""
    events = _events_module()
    assert events.record(migrated_conn, _meal_swapped_event()) is True
    migrated_conn.rollback()
    assert _rows(db_path) == [], "A1: record() committed; a rolled-back change kept its event"
