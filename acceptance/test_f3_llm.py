"""F3 llm.py (GitHub issue #12, specs/issues.md F3).

Criteria (prd 12):
    A2  every model call writes an llm_calls row with tokens and cost, including failed calls.
    A3  a call that would push the run or month over its cap is refused before it is sent.
    F3  (issue, no prd ID) prompts load from app/prompts with a hash logged per call.

Interface contract: specs/tech-design.md 7.1 (with 4, 7 and 16.5). These tests use only the
names it lists: `LLM`, `PURPOSES`, `RUN_CAPS`, `PRICES`, `CapExceeded`, `SpendLimitReached`,
`LLMError`, `load_prompt`, `LLM.start_run`, `LLM.end_run`, `LLM.call`, `LLM.month_spent_usd`,
and the `llm_calls` and `runs` tables from F3's migration.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Database: built by booting the F1 app (`app.main.app` with LADLE_DB_PATH on a temp file), as
  `acceptance/test_f1_app_skeleton.py` does, so every migration including F3's is applied.
  The contract does not say `LLM` migrates on its own, so the tests do not rely on it.
- Prompts: the contract fixes the location (`app/prompts/<name>.md`) and gives no override, and
  F3 ships no named prompt. Each test therefore writes its own synthetic prompt file there,
  named `zz_f3_acceptance_<random hex>`, before `app.llm` is imported, and removes it (and the
  folder, if the test made it) afterwards.
- Clock: rows are taken to be stamped from `now`, so the month boundary test drives both the
  month of the stored spend and the month of the check with one fake clock.
- The model client is a fake with the contract's two methods; it records every request. No key
  is read and no network is used (the H7 plugin would fail the run).
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
SONNET = "claude-sonnet-5-5"

# tech-design 7.1, verified 7 Dec (per token).
IN_PRICE = 2.0 / 1_000_000
OUT_PRICE = 10.0 / 1_000_000
CACHE_READ_PRICE = 0.10 / 1_000_000
CACHE_WRITE_PRICE = 2.50 / 1_000_000

# (purpose, effort, max_tokens), tech-design 7.1. bot_intent rose from 1,000 to 2,000 on his
# card, 12 Dec (decisions.md).
BOT_INTENT_MAX = 2000
PURPOSE_TABLE = [
    ("bot_intent", "low", BOT_INTENT_MAX),
    ("swap_preference", "low", 1000),
    ("note_parse", "low", 1000),
    ("normalization", "low", 1000),
    ("week_plan", "medium", 4000),
    ("daily_check", "medium", 2000),
    ("extraction", "medium", 4000),
]

RUN_CAP_TABLE = {
    "bot_message": 0.05,
    "notes": 0.02,
    "week_plan": 0.20,
    "daily_check": 0.10,
    "intake": 0.15,
}

# Request fields the caller must never be able to set (request allow-list).
FORBIDDEN_REQUEST_KEYS = {
    "temperature",
    "top_p",
    "top_k",
    "speed",
    "betas",
    "extra_headers",
    "extra_query",
    "extra_body",
    "metadata",
    "service_tier",
    "stop_sequences",
}

# Synthetic text only. The marker must never reach llm_calls.error.
LEAK_MARKER = "f3-marker-must-not-be-logged"
PROMPT_TEXT = "You are a synthetic F3 test prompt.\nAnswer with one word.\n"
OTHER_PROMPT_TEXT = "A second synthetic F3 prompt, different bytes.\n"

FIXED_NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)  # 15 Dec 2026, 11:30 IST


# ---------------------------------------------------------------------------------------------
# Fake model client


class FakeAPIError(Exception):
    """Stands in for an SDK error: classified only by `status_code` and message (7.1)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class FakeConnectionError(Exception):
    """An error with no `status_code`, like a connection reset or timeout."""


def usage(
    input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0
) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    )


def message(u: SimpleNamespace, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model=SONNET,
        content=[SimpleNamespace(type="text", text="ok")],
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=u,
    )


@dataclass
class FakeMessages:
    counted_tokens: int
    outcomes: list[Any]
    created: list[dict[str, Any]] = field(default_factory=list)
    counted: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        self.counted.append(request)
        return SimpleNamespace(input_tokens=self.counted_tokens)

    def create(self, **request: Any) -> Any:
        self.created.append(request)
        if not self.outcomes:
            raise AssertionError("F3 test: the fake client got more create calls than planned")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, counted_tokens: int, outcomes: list[Any]) -> None:
        self.messages = FakeMessages(counted_tokens, list(outcomes))


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def est(counted: int, max_tokens: int) -> float:
    return counted * IN_PRICE + max_tokens * OUT_PRICE


def cost(u: SimpleNamespace) -> float:
    return (
        u.input_tokens * IN_PRICE
        + u.output_tokens * OUT_PRICE
        + u.cache_read_input_tokens * CACHE_READ_PRICE
        + u.cache_creation_input_tokens * CACHE_WRITE_PRICE
    )


# ---------------------------------------------------------------------------------------------
# Fixtures: prompt files, migrated temp DB, fresh app.llm


@dataclass
class Prompts:
    folder: Path
    names: dict[str, str]  # label -> prompt name
    texts: dict[str, bytes]  # prompt name -> file bytes

    def sha(self, name: str) -> str:
        return hashlib.sha256(self.texts[name]).hexdigest()


def _app_dir() -> Path:
    spec = importlib.util.find_spec("app")
    if spec is None or not spec.submodule_search_locations:
        pytest.fail("F3: the `app` package cannot be found")
    return Path(next(iter(spec.submodule_search_locations)))


@pytest.fixture
def prompts() -> Iterator[Prompts]:
    folder = _app_dir() / "prompts"
    made_folder = not folder.exists()
    folder.mkdir(exist_ok=True)
    tag = uuid.uuid4().hex
    names = {"main": f"zz_f3_acceptance_{tag}", "other": f"zz_f3_acceptance_{tag}_b"}
    texts = {names["main"]: PROMPT_TEXT.encode(), names["other"]: OTHER_PROMPT_TEXT.encode()}
    paths = [folder / f"{n}.md" for n in texts]
    try:
        for path in paths:
            path.write_bytes(texts[path.stem])
        yield Prompts(folder, names, texts)
    finally:
        for path in paths:
            path.unlink(missing_ok=True)
        if made_folder and folder.exists() and not any(folder.iterdir()):
            folder.rmdir()


@dataclass
class Env:
    llm_mod: Any
    db_path: Path
    prompts: Prompts

    def make(
        self,
        client: FakeClient,
        *,
        month_cap_usd: float = 14.0,
        now: Callable[[], datetime] | None = None,
    ) -> Any:
        return self.llm_mod.LLM(
            self.db_path, client, month_cap_usd=month_cap_usd, now=now or Clock(FIXED_NOW)
        )

    def rows(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM llm_calls ORDER BY id")]

    def run_row(self, run_id: int) -> dict[str, Any]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        assert row is not None, f"F3: no runs row with id {run_id}"
        return dict(row)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompts: Prompts) -> Env:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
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
            pass  # startup applies every migration, F3's included
    except ImportError as exc:
        pytest.fail(f"F3: cannot boot the F1 app to migrate the temp DB: {exc!r}")
    try:
        llm_mod = importlib.import_module("app.llm")
    except ImportError as exc:
        pytest.fail(f"F3: cannot import app.llm (the only module that calls models): {exc!r}")
    with sqlite3.connect(db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = {"llm_calls", "runs"} - tables
    assert not missing, f"F3: migrations did not create {sorted(missing)} (tech-design 4)"
    return Env(llm_mod, db_path, prompts)


def _call(llm: Any, env: Env, run_id: int, purpose: str = "bot_intent", **kw: Any) -> Any:
    return llm.call(
        purpose=purpose,
        run_id=run_id,
        prompt=kw.pop("prompt", env.prompts.names["main"]),
        messages=[{"role": "user", "content": "synthetic test message"}],
        **kw,
    )


def _system_text(request: dict[str, Any]) -> str:
    system = request.get("system")
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            parts.append(text or "")
        return "".join(parts)
    return ""


def _effort(request: dict[str, Any]) -> Any:
    config = request.get("output_config") or {}
    return config.get("effort") if isinstance(config, dict) else getattr(config, "effort", None)


approx = pytest.approx


# ---------------------------------------------------------------------------------------------
# A2: every model call writes an llm_calls row with tokens and cost, including failed calls


def test_A2_successful_call_logs_tokens_and_cost(env: Env) -> None:
    u = usage(1000, 200, cache_read=5000, cache_write=400)
    client = FakeClient(counted_tokens=1200, outcomes=[message(u)])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    result = _call(llm, env, run_id)

    assert len(client.messages.created) == 1, "A2: the call was not sent exactly once"
    rows = env.rows()
    assert len(rows) == 1, f"A2: one sent call must write exactly one llm_calls row: {len(rows)}"
    row = rows[0]
    name = env.prompts.names["main"]
    assert row["run_id"] == run_id
    assert row["purpose"] == "bot_intent"
    assert row["model"] == SONNET
    assert row["prompt_name"] == name
    assert row["prompt_sha256"] == env.prompts.sha(name)
    assert (row["input_tokens"], row["output_tokens"]) == (1000, 200), "A2: tokens not logged"
    assert (row["cache_read"], row["cache_write"]) == (5000, 400), "A2: cache tokens not logged"
    assert row["cost_usd"] == approx(cost(u), abs=1e-9), "A2: cost_usd is not priced from usage"
    assert row["est_cost_usd"] == approx(est(1200, BOT_INTENT_MAX), abs=1e-9), (
        "A2: est_cost_usd wrong"
    )
    assert row["ok"] == 1
    assert not row["error"]
    assert row["latency_ms"] is not None and row["latency_ms"] >= 0
    assert row["created_at"], "A2: created_at missing"

    assert result.call_id == row["id"], "A2: LLMResult.call_id is not the llm_calls row id"
    assert result.cost_usd == approx(cost(u), abs=1e-9)
    assert result.message is not None and result.message.stop_reason == "end_turn"
    assert env.run_row(run_id)["spent_usd"] == approx(cost(u), abs=1e-9), (
        "A2: runs.spent_usd did not grow by the row's cost_usd"
    )


@pytest.mark.parametrize(
    "error",
    [
        FakeAPIError(500, f"internal error {LEAK_MARKER}"),
        FakeAPIError(400, f"invalid request {LEAK_MARKER}"),
        FakeConnectionError(f"connection reset {LEAK_MARKER}"),
    ],
    ids=["http500", "http400", "no_status"],
)
def test_A2_failed_call_logged_at_estimate(env: Env, error: Exception) -> None:
    client = FakeClient(counted_tokens=800, outcomes=[error])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises(env.llm_mod.LLMError):
        _call(llm, env, run_id)

    assert len(client.messages.created) == 1, "A2: a non-overload error must not be retried"
    rows = env.rows()
    assert len(rows) == 1, "A2: a failed call must still write exactly one llm_calls row"
    row = rows[0]
    expected = est(800, BOT_INTENT_MAX)
    assert row["ok"] == 0
    assert row["est_cost_usd"] == approx(expected, abs=1e-9)
    assert row["cost_usd"] == approx(expected, abs=1e-9), (
        "A2: a failed attempt with no usage must be charged at est_cost_usd"
    )
    assert row["run_id"] == run_id and row["purpose"] == "bot_intent"
    assert row["prompt_sha256"] == env.prompts.sha(env.prompts.names["main"])
    err = str(row["error"] or "")
    assert type(error).__name__ in err, f"A2: error must name the exception class: {err!r}"
    status = getattr(error, "status_code", None)
    if status is not None:
        assert str(status) in err, f"A2: error must carry the HTTP status: {err!r}"
    assert LEAK_MARKER not in err, "A2: error column must not hold response text"
    assert "synthetic" not in err, "A2: error column must not hold request or prompt text"
    assert env.run_row(run_id)["spent_usd"] == approx(expected, abs=1e-9)


def test_A2_overloaded_retried_once_each_attempt_logged(env: Env) -> None:
    u = usage(900, 100)
    client = FakeClient(counted_tokens=900, outcomes=[FakeAPIError(529, "overloaded"), message(u)])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    result = _call(llm, env, run_id)

    assert len(client.messages.created) == 2, "A2: a 529 must be retried exactly once"
    rows = env.rows()
    assert len(rows) == 2, f"A2: each attempt writes its own row, got {len(rows)}"
    first, second = rows
    assert first["ok"] == 0 and "529" in str(first["error"])
    assert first["cost_usd"] == approx(est(900, BOT_INTENT_MAX), abs=1e-9)
    assert second["ok"] == 1 and second["cost_usd"] == approx(cost(u), abs=1e-9)
    assert result.call_id == second["id"]
    assert env.run_row(run_id)["spent_usd"] == approx(est(900, BOT_INTENT_MAX) + cost(u), abs=1e-9)


def test_A2_overloaded_twice_raises_after_two_rows(env: Env) -> None:
    client = FakeClient(
        counted_tokens=900,
        outcomes=[FakeAPIError(529, "overloaded"), FakeAPIError(529, "overloaded")],
    )
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises(env.llm_mod.LLMError):
        _call(llm, env, run_id)

    assert len(client.messages.created) == 2, "A2: only one retry after an overload"
    rows = env.rows()
    assert [r["ok"] for r in rows] == [0, 0], "A2: both failed attempts must be logged"


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_A2_refusal_or_cutoff_is_logged_as_ok(env: Env, stop_reason: str) -> None:
    u = usage(700, 1000)
    client = FakeClient(counted_tokens=700, outcomes=[message(u, stop_reason)])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    result = _call(llm, env, run_id)

    assert result.message.stop_reason == stop_reason
    (row,) = env.rows()
    assert row["ok"] == 1, f"A2: a {stop_reason} stop is a successful call"
    assert row["cost_usd"] == approx(cost(u), abs=1e-9)


def test_A2_spend_limit_error_logged_and_raised(env: Env) -> None:
    error = FakeAPIError(400, "You have reached your specified API Usage Limit for this month")
    client = FakeClient(counted_tokens=500, outcomes=[error])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises(env.llm_mod.SpendLimitReached):
        _call(llm, env, run_id)

    (row,) = env.rows()
    assert row["ok"] == 0 and "400" in str(row["error"])


# ---------------------------------------------------------------------------------------------
# A3: a call that would push the run or month over its cap is refused before it is sent


def test_A3_run_cap_refuses_before_send(env: Env) -> None:
    client = FakeClient(counted_tokens=1000, outcomes=[message(usage(1, 1))])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=0.01)  # estimate is 0.022

    with pytest.raises(env.llm_mod.CapExceeded):
        _call(llm, env, run_id)

    assert client.messages.created == [], "A3: a call over the run cap was sent"
    (row,) = env.rows()
    assert row["ok"] == 0
    assert row["error"] == "cap_run"
    assert row["cost_usd"] == 0
    assert row["est_cost_usd"] == approx(est(1000, BOT_INTENT_MAX), abs=1e-9)
    assert env.run_row(run_id)["spent_usd"] == approx(0.0, abs=1e-12)


def test_A3_run_cap_counts_earlier_spend(env: Env) -> None:
    u = usage(1000, BOT_INTENT_MAX)  # costs 0.022, same as the estimate
    client = FakeClient(counted_tokens=1000, outcomes=[message(u) for _ in range(3)])
    llm = env.make(client)
    run_id = llm.start_run("bot_message")
    assert env.run_row(run_id)["cap_usd"] == approx(0.05), "A3: bot_message run cap is $0.05"

    for _ in range(2):  # spent 0.022, 0.044
        _call(llm, env, run_id)
    with pytest.raises(env.llm_mod.CapExceeded):  # 0.044 + 0.022 > 0.05
        _call(llm, env, run_id)

    assert len(client.messages.created) == 2, "A3: the third call should not have been sent"
    rows = env.rows()
    assert [r["ok"] for r in rows] == [1, 1, 0]
    assert rows[-1]["error"] == "cap_run"
    assert rows[-1]["est_cost_usd"] == approx(est(1000, BOT_INTENT_MAX), abs=1e-9), (
        "A3: bot_intent's estimate reserves its max_tokens of 2,000 (tech-design 7.1)"
    )
    assert env.run_row(run_id)["spent_usd"] == approx(2 * cost(u), abs=1e-9)


def test_A3_month_cap_refuses_before_send(env: Env) -> None:
    u = usage(1000, BOT_INTENT_MAX)  # 0.022, same as the estimate
    client = FakeClient(counted_tokens=1000, outcomes=[message(u), message(u)])
    llm = env.make(client, month_cap_usd=0.04)
    run_a = llm.start_run("test", cap_usd=1.0)
    _call(llm, env, run_a)
    run_b = llm.start_run("test", cap_usd=1.0)  # a fresh run: only the month cap can refuse

    with pytest.raises(env.llm_mod.CapExceeded):  # 0.022 + 0.022 > 0.04
        _call(llm, env, run_b)

    assert len(client.messages.created) == 1, "A3: a call over the month cap was sent"
    rows = env.rows()
    assert rows[-1]["ok"] == 0 and rows[-1]["error"] == "cap_month"
    assert rows[-1]["cost_usd"] == 0
    assert llm.month_spent_usd() == approx(cost(u), abs=1e-9)


def test_A3_month_is_calendar_month_in_kolkata(env: Env) -> None:
    u = usage(1000, BOT_INTENT_MAX)  # 0.022, same as the estimate
    clock = Clock(datetime(2026, 11, 30, 18, 0, tzinfo=UTC))  # 30 Nov, 23:30 IST
    client = FakeClient(counted_tokens=1000, outcomes=[message(u), message(u)])
    llm = env.make(client, month_cap_usd=0.04, now=clock)
    run_id = llm.start_run("test", cap_usd=1.0)
    _call(llm, env, run_id)

    clock.at = datetime(2026, 11, 30, 18, 20, tzinfo=UTC)  # 30 Nov, 23:50 IST: same month
    with pytest.raises(env.llm_mod.CapExceeded):
        _call(llm, env, run_id)
    assert env.rows()[-1]["error"] == "cap_month"

    clock.at = datetime(2026, 11, 30, 18, 45, tzinfo=UTC)  # 1 Dec, 00:15 IST: new month
    assert llm.month_spent_usd() == approx(0.0, abs=1e-12), (
        "A3: November (IST) spend counted in December; months are calendar months in Kolkata"
    )
    _call(llm, env, run_id)
    assert len(client.messages.created) == 2
    assert llm.month_spent_usd() == approx(cost(u), abs=1e-9)


def test_A3_overload_retry_rechecks_cap(env: Env) -> None:
    client = FakeClient(
        counted_tokens=1000, outcomes=[FakeAPIError(529, "overloaded"), message(usage(1, 1))]
    )
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=0.04)  # first attempt charged 0.022; retry needs 0.044

    with pytest.raises(env.llm_mod.CapExceeded):
        _call(llm, env, run_id)

    assert len(client.messages.created) == 1, "A3: the retry was sent past the run cap"
    rows = env.rows()
    assert [r["ok"] for r in rows] == [0, 0]
    assert "529" in str(rows[0]["error"]) and rows[1]["error"] == "cap_run"


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (400, "You have reached your specified API usage limits."),
        (402, "Spend limit reached for this organization"),
        (403, "Your CREDIT BALANCE is too low to access the API"),
    ],
)
def test_A3_spend_limit_error_is_a_cap(env: Env, status: int, text: str) -> None:
    client = FakeClient(counted_tokens=500, outcomes=[FakeAPIError(status, text)])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises(env.llm_mod.SpendLimitReached) as caught:
        _call(llm, env, run_id)

    assert isinstance(caught.value, env.llm_mod.CapExceeded), (
        "A3: SpendLimitReached must be a CapExceeded so callers fall back the same way"
    )
    assert len(client.messages.created) == 1, "A3: a spend-limit answer must not be retried"
    assert len(env.rows()) == 1


def test_A3_run_caps_and_kinds(env: Env) -> None:
    llm = env.make(FakeClient(counted_tokens=1, outcomes=[]))
    assert dict(env.llm_mod.RUN_CAPS).items() >= RUN_CAP_TABLE.items(), (
        "A3: RUN_CAPS must match tech-design 7.1"
    )
    for kind, cap in RUN_CAP_TABLE.items():
        run_id = llm.start_run(kind)
        row = env.run_row(run_id)
        assert row["kind"] == kind and row["cap_usd"] == approx(cap), f"A3: {kind} cap wrong"
        assert row["started_at"]
    with pytest.raises(ValueError):
        llm.start_run("no_such_kind")
    for kind in ("eval", "test"):
        with pytest.raises((ValueError, TypeError)):
            llm.start_run(kind)  # cap must be passed
    run_id = llm.start_run("eval", cap_usd=0.5)
    assert env.run_row(run_id)["cap_usd"] == approx(0.5)
    llm.end_run(run_id, "ok")
    row = env.run_row(run_id)
    assert row["outcome"] == "ok" and row["ended_at"], "A3: end_run must set ended_at and outcome"


def test_A3_unknown_purpose_or_prompt_refused_before_send(env: Env) -> None:
    client = FakeClient(counted_tokens=100, outcomes=[message(usage(1, 1))])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises(ValueError):
        _call(llm, env, run_id, purpose="capture")  # capture is not a purpose here
    with pytest.raises(ValueError):
        _call(llm, env, run_id, prompt="zz_f3_acceptance_missing_prompt")
    with pytest.raises(ValueError):
        _call(llm, env, run_id, prompt="../pyproject")
    assert client.messages.created == [], "A3: an invalid call was sent"


@pytest.mark.parametrize(("purpose", "effort", "max_tokens"), PURPOSE_TABLE)
def test_A3_request_built_from_purpose_only(
    env: Env, purpose: str, effort: str, max_tokens: int
) -> None:
    """Model, effort and max_tokens (which bound cost) come from the purpose, never the caller."""
    purposes = env.llm_mod.PURPOSES
    names = (
        set(purposes)
        if isinstance(purposes, Mapping)
        else {getattr(p, "name", getattr(p, "purpose", p)) for p in purposes}
    )
    assert names == {p for p, _, _ in PURPOSE_TABLE}, (
        "A3: PURPOSES must have exactly the purposes in tech-design 7.1"
    )
    client = FakeClient(counted_tokens=100, outcomes=[message(usage(100, 10))])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    _call(llm, env, run_id, purpose=purpose)

    (request,) = client.messages.created
    assert request.get("model") == SONNET, "A3: model must be claude-sonnet-5-5 (locked)"
    assert request.get("max_tokens") == max_tokens, f"A3: {purpose} max_tokens wrong"
    assert _effort(request) == effort, f"A3: {purpose} effort wrong"
    assert not FORBIDDEN_REQUEST_KEYS & set(request), (
        f"A3: request has fields outside the allow-list: {FORBIDDEN_REQUEST_KEYS & set(request)}"
    )
    (row,) = env.rows()
    assert row["est_cost_usd"] == approx(est(100, max_tokens), abs=1e-9)


@pytest.mark.parametrize(
    "extra",
    [{"model": "claude-opus-5-5"}, {"max_tokens": 64000}, {"temperature": 1.0}],
    ids=["model", "max_tokens", "temperature"],
)
def test_A3_caller_cannot_override_request_fields(env: Env, extra: dict[str, Any]) -> None:
    client = FakeClient(counted_tokens=100, outcomes=[message(usage(1, 1))])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)

    with pytest.raises((TypeError, ValueError)):
        _call(llm, env, run_id, **extra)
    assert client.messages.created == [], "A3: a call with a forbidden field was sent"


# ---------------------------------------------------------------------------------------------
# F3: prompts load from app/prompts with a hash logged per call


def test_F3_load_prompt_reads_app_prompts_with_sha256(env: Env) -> None:
    name = env.prompts.names["main"]
    prompt = env.llm_mod.load_prompt(name)
    assert prompt.name == name
    assert prompt.text == PROMPT_TEXT
    assert prompt.sha256 == env.prompts.sha(name), "F3: sha256 must be of the file's bytes"


@pytest.mark.parametrize("bad", ["Bot_Intent", "bot-intent", "../secret", "a/b", "", "x.md"])
def test_F3_load_prompt_rejects_bad_names(env: Env, bad: str) -> None:
    with pytest.raises(ValueError):
        env.llm_mod.load_prompt(bad)


def test_F3_prompt_is_system_and_hash_logged_per_call(env: Env) -> None:
    client = FakeClient(counted_tokens=100, outcomes=[message(usage(10, 1)), message(usage(10, 1))])
    llm = env.make(client)
    run_id = llm.start_run("test", cap_usd=1.0)
    main, other = env.prompts.names["main"], env.prompts.names["other"]

    _call(llm, env, run_id, prompt=main)
    _call(llm, env, run_id, prompt=other)

    texts = [_system_text(r) for r in client.messages.created]
    assert texts == [PROMPT_TEXT, OTHER_PROMPT_TEXT], "F3: the prompt file is the system prompt"
    rows = env.rows()
    assert [(r["prompt_name"], r["prompt_sha256"]) for r in rows] == [
        (main, env.prompts.sha(main)),
        (other, env.prompts.sha(other)),
    ], "F3: each call must log its own prompt name and SHA-256"
