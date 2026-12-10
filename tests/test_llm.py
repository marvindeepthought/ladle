"""Unit tests for app/llm.py edges the F3 acceptance tests don't cover (builder's tests)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import db, llm

NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)


class _Messages:
    def __init__(self, count_error: Exception | None = None) -> None:
        self.count_error = count_error
        self.created: list[dict[str, Any]] = []

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        if self.count_error is not None:
            raise self.count_error
        return SimpleNamespace(input_tokens=100)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        u = SimpleNamespace(input_tokens=100, output_tokens=10)  # no cache fields at all
        return SimpleNamespace(stop_reason="end_turn", usage=u, content=[])


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    return path


@pytest.fixture
def prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    folder = tmp_path / "prompts"
    folder.mkdir()
    (folder / "unit_prompt.md").write_text("synthetic unit prompt\n", encoding="utf-8")
    monkeypatch.setattr(llm, "PROMPTS_DIR", folder)
    return "unit_prompt"


def _llm(db_path: Path, messages: _Messages) -> llm.LLM:
    return llm.LLM(db_path, SimpleNamespace(messages=messages), now=lambda: NOW)


def _rows(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM llm_calls ORDER BY id"))
    finally:
        conn.close()


def test_usage_without_cache_fields_costs_from_tokens(db_path: Path, prompt: str) -> None:
    model = _llm(db_path, _Messages())
    run_id = model.start_run("test", cap_usd=1.0)
    result = model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    assert result.cost_usd == pytest.approx((100 * 2.0 + 10 * 10.0) / 1_000_000)
    (row,) = _rows(db_path)
    assert (row["cache_read"], row["cache_write"]) == (0, 0)


def test_tools_and_output_format_pass_through(db_path: Path, prompt: str) -> None:
    messages = _Messages()
    model = _llm(db_path, messages)
    run_id = model.start_run("test", cap_usd=1.0)
    tool = {"name": "choose_action", "input_schema": {"type": "object"}, "strict": True}
    fmt = {"type": "json_schema", "schema": {"type": "object"}}
    model.call(
        purpose="bot_intent",
        run_id=run_id,
        prompt=prompt,
        messages=[{"role": "user", "content": "x"}],
        tools=[tool],
        tool_choice={"type": "auto"},
        output_format=fmt,
    )
    (request,) = messages.created
    assert request["tools"] == [tool]
    assert request["tool_choice"] == {"type": "auto"}
    assert request["output_config"] == {"effort": "low", "format": fmt}
    assert "thinking" not in request  # model default (adaptive)


def test_token_count_failure_is_logged_and_raised(db_path: Path, prompt: str) -> None:
    err = RuntimeError("synthetic count failure")
    model = _llm(db_path, _Messages(count_error=err))
    run_id = model.start_run("test", cap_usd=1.0)
    with pytest.raises(llm.LLMError):
        model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    (row,) = _rows(db_path)
    assert row["ok"] == 0 and row["cost_usd"] == 0
    assert row["error"] == "count_tokens RuntimeError"


def test_call_needs_an_existing_run(db_path: Path, prompt: str) -> None:
    messages = _Messages()
    model = _llm(db_path, messages)
    with pytest.raises(ValueError):
        model.call(purpose="bot_intent", run_id=999, prompt=prompt, messages=[])
    assert messages.created == []


def test_fixed_cap_kinds_refuse_a_caller_cap(db_path: Path) -> None:
    model = _llm(db_path, _Messages())
    with pytest.raises(ValueError):
        model.start_run("bot_message", cap_usd=5.0)
    with pytest.raises(ValueError):
        model.start_run("test", cap_usd=-1.0)


def test_end_run_unknown_id(db_path: Path) -> None:
    with pytest.raises(ValueError):
        _llm(db_path, _Messages()).end_run(12345, "ok")


def test_llm_calls_is_append_only(db_path: Path, prompt: str) -> None:
    model = _llm(db_path, _Messages())
    run_id = model.start_run("test", cap_usd=1.0)
    model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE llm_calls SET cost_usd = 0")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM llm_calls")
    finally:
        conn.close()


def test_naive_clock_is_refused(db_path: Path) -> None:
    model = llm.LLM(
        db_path, SimpleNamespace(messages=_Messages()), now=lambda: datetime(2026, 1, 1)
    )
    with pytest.raises(ValueError):
        model.start_run("test", cap_usd=1.0)


@pytest.mark.parametrize(
    ("at", "start", "end"),
    [
        # 1 Jan 00:10 IST is still 31 Dec in UTC.
        (datetime(2025, 12, 31, 18, 40, tzinfo=UTC), "2025-12-31T18:30", "2026-01-31T18:30"),
        (datetime(2026, 12, 31, 18, 29, tzinfo=UTC), "2026-11-30T18:30", "2026-12-31T18:30"),
    ],
)
def test_month_bounds_are_kolkata_months(at: datetime, start: str, end: str) -> None:
    got_start, got_end = llm._month_bounds(at)
    assert got_start.startswith(start) and got_end.startswith(end)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (SimpleNamespace(status_code=529), "overloaded"),
        (SimpleNamespace(status_code=400), "error"),
        (SimpleNamespace(status_code="529"), "error"),
        (SimpleNamespace(), "error"),
    ],
)
def test_classify(exc: Any, kind: str) -> None:
    class E(Exception):
        pass

    e = E("plain")
    for key, value in vars(exc).items():
        setattr(e, key, value)
    assert llm._classify(e)[0] == kind


def test_make_client_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        llm.make_client()


def test_make_client_turns_sdk_retries_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    client = llm.make_client()
    assert client.max_retries == 0


def test_every_purpose_is_priced() -> None:
    for purpose in llm.PURPOSES.values():
        assert purpose.model in llm.PRICES
        assert purpose.model == "claude-sonnet-5-5"


class _StatusError(Exception):
    def __init__(self, status_code: int, text: str) -> None:
        super().__init__(text)
        self.status_code = status_code


class _CountFails(_Messages):
    def __init__(self, errors: list[Exception]) -> None:
        super().__init__()
        self.errors = errors
        self.counts = 0

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        self.counts += 1
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(input_tokens=100)


def test_spend_limit_on_token_count_is_a_cap(db_path: Path, prompt: str) -> None:
    messages = _CountFails([_StatusError(400, "Your credit balance is too low")])
    model = _llm(db_path, messages)
    run_id = model.start_run("test", cap_usd=1.0)
    with pytest.raises(llm.SpendLimitReached):
        model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    assert messages.created == [] and messages.counts == 1
    (row,) = _rows(db_path)
    assert row["error"] == "count_tokens _StatusError 400"


def test_overloaded_token_count_is_retried_once(db_path: Path, prompt: str) -> None:
    messages = _CountFails([_StatusError(529, "overloaded")])
    model = _llm(db_path, messages)
    run_id = model.start_run("test", cap_usd=1.0)
    model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    assert messages.counts == 2 and len(messages.created) == 1
    assert [r["ok"] for r in _rows(db_path)] == [0, 1]


def test_calls_in_flight_count_against_the_cap(db_path: Path, prompt: str) -> None:
    """Two calls at once: the second is refused while the first's estimate is reserved."""
    import threading

    started, release = threading.Event(), threading.Event()

    class _Slow(_Messages):
        def create(self, **request: Any) -> SimpleNamespace:
            started.set()
            assert release.wait(5)
            return super().create(**request)

    messages = _Slow()
    model = _llm(db_path, messages)
    est = (100 * 2.0 + 1_000 * 10.0) / 1_000_000  # bot_intent: 100 counted, 1,000 max
    run_id = model.start_run("test", cap_usd=est * 1.5)  # room for one call, not two
    errors: list[BaseException] = []

    def first() -> None:
        try:
            model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=first)
    thread.start()
    assert started.wait(5)
    try:
        with pytest.raises(llm.CapExceeded):
            model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, messages=[])
    finally:
        release.set()
        thread.join(5)
    assert errors == []
    assert [r["error"] for r in _rows(db_path)] == ["cap_run", None]
    assert llm._reserved_total == pytest.approx(0.0)  # released after logging


def test_prompt_name_with_trailing_newline_is_refused() -> None:
    with pytest.raises(ValueError):
        llm.load_prompt("abc\n")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"messages": [{"role": "system", "content": "x"}]},
        {"messages": [{"role": "user", "content": "x", "extra": 1}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}
                    ],
                }
            ]
        },
        {"tools": [{"type": "advisor_20260301", "name": "advisor"}]},
        {"tools": [{"name": "t", "input_schema": {}, "cache_control": {"type": "ephemeral"}}]},
        {"tool_choice": {"type": "any"}},
        {"tool_choice": {"type": "tool", "name": "t"}},
    ],
    ids=["system_role", "extra_key", "cache_control", "server_tool", "tool_cache", "any", "tool"],
)
def test_inputs_outside_the_allow_list_are_refused(
    db_path: Path, prompt: str, kwargs: dict[str, Any]
) -> None:
    messages = _Messages()
    model = _llm(db_path, messages)
    run_id = model.start_run("test", cap_usd=1.0)
    args: dict[str, Any] = {"messages": [{"role": "user", "content": "x"}], **kwargs}
    with pytest.raises(ValueError):
        model.call(purpose="bot_intent", run_id=run_id, prompt=prompt, **args)
    assert messages.created == [] and _rows(db_path) == []
