"""The only way Ladle calls a model (issue F3; tech-design 7, 7.1 and 16.5).

Every request is built here from a purpose (model, effort and max_tokens are fixed per
purpose, so they bound the cost) plus the caller's prompt name, messages, tools and output
format. Nothing else can be passed: that is the request allow-list.

Before a request is sent, its worst case is estimated (counted input tokens at the input price
plus max_tokens at the output price) and refused with `CapExceeded` if it would push the run or
the calendar month (Asia/Kolkata) over its cap. Every attempt that is sent, and every refusal,
writes one append-only `llm_calls` row on its own SQLite connection; a failed attempt with no
usage is charged at its estimate. An overloaded answer (HTTP 529) is retried once, after the
caps are checked again. The SDK's own retries are off (`max_retries=0`).

`llm_calls.error` holds only the exception class name and HTTP status, never request or
response text, so household text can't leak into the cost log.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from app import clock, db

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
LOCAL_TZ = clock.IST  # Asia/Kolkata: fixed +05:30, no daylight saving
MONTH_CAP_USD = 14.0  # cost-estimate.md, Locked 7 Dec

SONNET = "claude-sonnet-5-5"  # every purpose (Locked 7 Dec, decision card)


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float


# tech-design 14 (platform.claude.com pricing page, fetched and verified 7 Dec 2026). Haiku's
# cache prices are not in that table, so they are not set: a Haiku purpose needs them first.
PRICES: Mapping[str, Price] = MappingProxyType(
    {
        SONNET: Price(input=2.0, output=10.0, cache_read=0.10, cache_write=2.50),
    }
)


@dataclass(frozen=True)
class Purpose:
    name: str
    model: str
    effort: str
    max_tokens: int


# tech-design 7 and 7.1. Changing a model, effort or max_tokens needs Kirushanth (gates.md).
PURPOSES: Mapping[str, Purpose] = MappingProxyType(
    {
        p.name: p
        for p in (
            Purpose("bot_intent", SONNET, "low", 1_000),
            Purpose("swap_preference", SONNET, "low", 1_000),
            Purpose("note_parse", SONNET, "low", 1_000),
            Purpose("normalization", SONNET, "low", 1_000),
            Purpose("week_plan", SONNET, "medium", 4_000),
            Purpose("daily_check", SONNET, "medium", 2_000),
            Purpose("extraction", SONNET, "medium", 4_000),
        )
    }
)

# Run caps in USD (cost-estimate.md, Caps). `eval` and `test` take their cap from the caller.
RUN_CAPS: Mapping[str, float] = MappingProxyType(
    {
        "bot_message": 0.05,
        "notes": 0.02,
        "week_plan": 0.20,
        "daily_check": 0.10,
        "intake": 0.15,
    }
)
CALLER_CAPPED_KINDS = frozenset({"eval", "test"})

_PROMPT_NAME = re.compile(r"^[a-z0-9_]+$")
_SPEND_LIMIT_STATUSES = frozenset({400, 402, 403})
# [guess, unverified] how the API words a workspace spend limit or an empty balance.
_SPEND_LIMIT_WORDS = ("usage limit", "spend limit", "credit balance")
_OVERLOADED = 529

# In-flight estimates, shared by every LLM instance in the process (tech-design 1: one
# process). A call reserves its estimate under the lock when it passes the cap check and
# releases it once its row is logged, so two calls running at once can't both slip under a
# cap that only one of them fits.
_RESERVE_LOCK = threading.Lock()
_reserved_by_run: dict[int, float] = {}
_reserved_total = 0.0


class LLMError(RuntimeError):
    """The model call failed; its attempt is already in llm_calls."""


class CapExceeded(LLMError):
    """Refused: the call would pass the run or month cap. Callers fall back (tech-design 7)."""


class SpendLimitReached(CapExceeded):
    """The API said a spend or usage limit was reached; handled like the cap."""


@dataclass(frozen=True)
class Prompt:
    name: str
    text: str
    sha256: str


@dataclass(frozen=True)
class LLMResult:
    message: Any
    call_id: int
    cost_usd: float


def load_prompt(name: str) -> Prompt:
    """Read `app/prompts/<name>.md`; the hash is of the file's bytes."""
    if not isinstance(name, str) or not _PROMPT_NAME.fullmatch(name):
        raise ValueError(f"prompt names are [a-z0-9_]+: {name!r}")
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        raise ValueError(f"no prompt file app/prompts/{name}.md")
    data = path.read_bytes()
    return Prompt(name, data.decode("utf-8"), hashlib.sha256(data).hexdigest())


def make_client() -> Any:
    """The real client, from ANTHROPIC_API_KEY. The SDK's retries are off; `LLM` retries once."""
    import anthropic

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    return anthropic.Anthropic(api_key=key, max_retries=0, timeout=120.0)


def _stamp(at: datetime) -> str:
    """One fixed ISO format in UTC, so stored times compare correctly as text."""
    if at.tzinfo is None:
        raise ValueError("now() must return an aware datetime")
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _month_bounds(at: datetime) -> tuple[str, str]:
    """Start and end (UTC stamps) of the Asia/Kolkata calendar month containing `at`."""
    local = at.astimezone(LOCAL_TZ)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    return _stamp(start), _stamp(end)


def _cost(price: Price, input_tokens: int, output_tokens: int, read: int, write: int) -> float:
    return (
        input_tokens * price.input
        + output_tokens * price.output
        + read * price.cache_read
        + write * price.cache_write
    ) / 1_000_000


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int) else 0


def _classify(exc: BaseException) -> tuple[str, int | None]:
    """Kind ('spend_limit', 'overloaded', 'error') and HTTP status of a failed attempt."""
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) else None
    if status in _SPEND_LIMIT_STATUSES:
        text = str(exc).lower()
        if any(word in text for word in _SPEND_LIMIT_WORDS):
            return "spend_limit", status
    if status == _OVERLOADED:
        return "overloaded", status
    return "error", status


@dataclass
class _Attempt:
    run_id: int
    purpose: Purpose
    prompt: Prompt
    est_cost_usd: float


class LLM:
    """Model calls with caps and a cost log. One instance per process is enough."""

    def __init__(
        self,
        db_path: Path,
        client: Any,
        *,
        month_cap_usd: float = MONTH_CAP_USD,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._client = client
        self._month_cap_usd = float(month_cap_usd)
        self._now = now or clock.now  # replay freezes it (tech-design 6.1)

    # Runs -------------------------------------------------------------------------------

    def start_run(self, kind: str, *, cap_usd: float | None = None) -> int:
        if kind in RUN_CAPS:
            if cap_usd is not None:
                raise ValueError(f"run kind {kind!r} has a fixed cap; don't pass cap_usd")
            cap = RUN_CAPS[kind]
        elif kind in CALLER_CAPPED_KINDS:
            if cap_usd is None:
                raise ValueError(f"run kind {kind!r} needs cap_usd")
            cap = float(cap_usd)
            if cap < 0:
                raise ValueError("cap_usd must not be negative")
        else:
            raise ValueError(f"unknown run kind {kind!r}")
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO runs (kind, started_at, cap_usd) VALUES (?, ?, ?)",
                (kind, _stamp(self._now()), cap),
            )
            run_id = cur.lastrowid
        finally:
            conn.close()
        if run_id is None:
            raise LLMError("runs insert returned no id")
        return int(run_id)

    def end_run(self, run_id: int, outcome: str) -> None:
        conn = self._connect()
        try:
            cur = conn.execute(
                "UPDATE runs SET ended_at = ?, outcome = ? WHERE id = ?",
                (_stamp(self._now()), outcome, run_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"no run {run_id}")
        finally:
            conn.close()

    # Spend ------------------------------------------------------------------------------

    def month_spent_usd(self) -> float:
        start, end = _month_bounds(self._now())
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls "
                "WHERE created_at >= ? AND created_at < ?",
                (start, end),
            ).fetchone()
        finally:
            conn.close()
        return float(row[0])

    # Calls ------------------------------------------------------------------------------

    def call(
        self,
        *,
        purpose: str,
        run_id: int,
        prompt: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Mapping[str, Any] | None = None,
        output_format: Mapping[str, Any] | None = None,
    ) -> LLMResult:
        spec = PURPOSES.get(purpose)
        if spec is None:
            raise ValueError(f"unknown purpose {purpose!r}")
        loaded = load_prompt(prompt)
        self._require_run(run_id)
        price = PRICES[spec.model]

        messages = list(messages)
        tools = list(tools) if tools is not None else None
        _check_inputs(messages, tools, tool_choice)
        output_config: dict[str, Any] = {"effort": spec.effort}
        if output_format is not None:
            output_config["format"] = dict(output_format)
        request: dict[str, Any] = {
            "model": spec.model,
            "system": loaded.text,
            "messages": [dict(m) for m in messages],
            "output_config": output_config,
        }
        if tools is not None:
            request["tools"] = [dict(t) for t in tools]
        if tool_choice is not None:
            request["tool_choice"] = dict(tool_choice)

        counted = self._count_tokens(request, _Attempt(run_id, spec, loaded, 0.0))
        est = _cost(price, _int(counted.input_tokens), spec.max_tokens, 0, 0)
        attempt = _Attempt(run_id, spec, loaded, est)
        request["max_tokens"] = spec.max_tokens

        for try_number in (1, 2):
            self._reserve(attempt)
            try:
                started = time.monotonic()
                try:
                    message = self._client.messages.create(**request)
                except Exception as exc:
                    latency = _ms(started)
                    kind, status = _classify(exc)
                    error = _describe(exc, status)
                    self._log(attempt, None, est, ok=False, error=error, ms=latency)
                    if kind == "spend_limit":
                        self._raise_spend_alert()
                        raise SpendLimitReached(f"API spend limit (HTTP {status})") from exc
                    if kind == "overloaded" and try_number == 1:
                        continue
                    raise LLMError(f"model call failed: {error}") from exc
                latency = _ms(started)
                u = message.usage
                tokens = (
                    _int(u.input_tokens),
                    _int(u.output_tokens),
                    _int(getattr(u, "cache_read_input_tokens", 0)),
                    _int(getattr(u, "cache_creation_input_tokens", 0)),
                )
                spent = _cost(price, *tokens)
                call_id = self._log(attempt, tokens, spent, ok=True, error=None, ms=latency)
                return LLMResult(message, call_id, spent)
            finally:
                self._release(attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    # Internals --------------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        return db.connect(self._db_path)

    def _raise_spend_alert(self) -> None:
        """Raise the `spend_limit` alert (A1, tech-design 11.2); never hides the API error."""
        try:
            from app import alerts  # imported here: alerts imports this module

            alerts.record_spend_limit(self._db_path)
        except Exception as exc:  # noqa: BLE001 (log by type only)
            logging.getLogger(__name__).warning(
                "spend_limit alert not written: %s", type(exc).__name__
            )

    def _require_run(self, run_id: int) -> None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ValueError(f"no run {run_id}; call start_run first")

    def _count_tokens(self, request: dict[str, Any], attempt: _Attempt) -> Any:
        """Count input tokens; one retry on overload. A failure sends nothing and logs a row."""
        for try_number in (1, 2):
            try:
                return self._client.messages.count_tokens(**request)
            except Exception as exc:
                kind, status = _classify(exc)
                self._log_refusal(attempt, f"count_tokens {_describe(exc, status)}")
                if kind == "spend_limit":
                    self._raise_spend_alert()
                    raise SpendLimitReached(f"API spend limit (HTTP {status})") from exc
                if kind == "overloaded" and try_number == 1:
                    continue
                raise LLMError(f"token count failed: {_describe(exc, status)}") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def _reserve(self, attempt: _Attempt) -> None:
        """Check both caps, counting calls in flight, and reserve this attempt's estimate."""
        global _reserved_total
        with _RESERVE_LOCK:
            conn = self._connect()
            try:
                run = conn.execute(
                    "SELECT cap_usd, spent_usd FROM runs WHERE id = ?", (attempt.run_id,)
                ).fetchone()
            finally:
                conn.close()
            cap_usd, spent_usd = float(run[0]), float(run[1])
            in_flight_run = _reserved_by_run.get(attempt.run_id, 0.0)
            if spent_usd + in_flight_run + attempt.est_cost_usd > cap_usd + 1e-12:
                self._log_refusal(attempt, "cap_run")
                raise CapExceeded(f"run {attempt.run_id} cap ${cap_usd:.2f} would be passed")
            month = self.month_spent_usd() + _reserved_total
            if month + attempt.est_cost_usd > self._month_cap_usd + 1e-12:
                self._log_refusal(attempt, "cap_month")
                raise CapExceeded(f"month cap ${self._month_cap_usd:.2f} would be passed")
            _reserved_by_run[attempt.run_id] = in_flight_run + attempt.est_cost_usd
            _reserved_total += attempt.est_cost_usd

    def _release(self, attempt: _Attempt) -> None:
        """Drop this attempt's reservation; its real cost is in llm_calls by now."""
        global _reserved_total
        with _RESERVE_LOCK:
            left = _reserved_by_run.get(attempt.run_id, 0.0) - attempt.est_cost_usd
            if left > 1e-12:
                _reserved_by_run[attempt.run_id] = left
            else:
                _reserved_by_run.pop(attempt.run_id, None)
            _reserved_total = max(0.0, _reserved_total - attempt.est_cost_usd)

    def _log_refusal(self, attempt: _Attempt, error: str) -> None:
        self._log(attempt, None, 0.0, ok=False, error=error, ms=None)

    def _log(
        self,
        attempt: _Attempt,
        tokens: tuple[int, int, int, int] | None,
        cost_usd: float,
        *,
        ok: bool,
        error: str | None,
        ms: int | None,
    ) -> int:
        """Write one llm_calls row and add its cost to the run, in one transaction."""
        input_tokens, output_tokens, cache_read, cache_write = tokens or (None, None, None, None)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT INTO llm_calls (run_id, purpose, model, prompt_name, prompt_sha256, "
                "input_tokens, output_tokens, cache_read, cache_write, cost_usd, est_cost_usd, "
                "ok, error, latency_ms, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt.run_id,
                    attempt.purpose.name,
                    attempt.purpose.model,
                    attempt.prompt.name,
                    attempt.prompt.sha256,
                    input_tokens,
                    output_tokens,
                    cache_read,
                    cache_write,
                    cost_usd,
                    attempt.est_cost_usd,
                    1 if ok else 0,
                    error,
                    ms,
                    _stamp(self._now()),
                ),
            )
            if cost_usd:
                conn.execute(
                    "UPDATE runs SET spent_usd = spent_usd + ? WHERE id = ?",
                    (cost_usd, attempt.run_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        if cur.lastrowid is None:
            raise LLMError("llm_calls insert returned no id")
        return int(cur.lastrowid)


_MESSAGE_KEYS = frozenset({"role", "content"})
_TOOL_KEYS = frozenset({"name", "description", "input_schema", "strict", "type"})
_TOOL_CHOICE_KEYS = frozenset({"type", "disable_parallel_tool_use"})


def _has_cache_control(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "cache_control" in value or any(_has_cache_control(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_has_cache_control(v) for v in value)
    return False


def _check_inputs(
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    tool_choice: Mapping[str, Any] | None,
) -> None:
    """Request allow-list for what the caller passes (tech-design 7.1).

    Only user and assistant messages, only client tools (no server tools such as the advisor,
    which would run another model the estimate doesn't cover), tool_choice `auto` or `none`,
    and no `cache_control` (caching is for capture only, and a cache write costs more than
    the estimate's input price).
    """
    for m in messages:
        role = m.get("role")
        if set(m) - _MESSAGE_KEYS or not isinstance(role, str) or role not in {"user", "assistant"}:
            raise ValueError("messages may hold only role (user or assistant) and content")
    for t in tools or ():
        if set(t) - _TOOL_KEYS or t.get("type", "custom") != "custom":
            raise ValueError("only client tools (name, description, input_schema, strict)")
    if tool_choice is not None and (
        set(tool_choice) - _TOOL_CHOICE_KEYS or tool_choice.get("type") not in {"auto", "none"}
    ):
        raise ValueError("tool_choice must be auto or none")
    if _has_cache_control([messages, tools or []]):
        raise ValueError("cache_control is not allowed in app calls")


def _describe(exc: BaseException, status: int | None) -> str:
    """Class name and status only: no request or response text (tech-design 7.1)."""
    name = type(exc).__name__
    return f"{name} {status}" if status is not None else name


def _ms(started: float) -> int:
    return max(0, round((time.monotonic() - started) * 1000))
