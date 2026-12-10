"""Item normalization (I2, issue #19; contract in specs/tech-design.md 7.2; prd 5.4 step 3).

Raw bill names become catalog items in this order: a confirmed alias with the same name key,
then a fuzzy match (score >= FUZZY_MIN), then a model suggestion. A suggestion is only
returned: it becomes an alias when a household member confirms it (`confirm_alias`, called by
the bot actions that log `intake_confirmed` / `line_corrected`). Nothing here commits or writes
an event; callers own the transaction.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app import clock
from app import llm as app_llm

FUZZY_MIN = 90  # [guess] prd 5.4
BATCH_MAX = 25  # [guess] 1,000 output tokens hold the answer and adaptive thinking (7.2)
PURPOSE = "normalization"
PROMPT = "normalize_items"

SOURCES = ("alias", "fuzzy", "model", "none")

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
# Quantity words dropped for fuzzy matching only: 500g, 1.5kg, 2pcs, x2, 3x, bare numbers.
_QTY_WORD = re.compile(
    r"^(?:\d+(?:\.\d+)?(?:g|gm|gms|kg|ml|l|ltr|pc|pcs)?|x\d+|\d+x|g|gm|gms|kg|ml|l|ltr|pc|pcs|x)$"
)


@dataclass(frozen=True)
class Match:
    raw_name: str
    item: str | None
    source: str
    score: float | None

    @property
    def needs_confirmation(self) -> bool:
        return self.source == "model"


def name_key(raw: str) -> str:
    """NFKC, case-folded, every run of non letters/digits to one space, trimmed."""
    text = unicodedata.normalize("NFKC", raw).casefold()
    return " ".join(_NON_WORD.sub(" ", text).split())


def _fuzzy_key(raw: str) -> str:
    # name_key already turned "1.5kg" into "1 5kg"; both parts are quantity words.
    words = name_key(raw).split()
    return " ".join(w for w in words if not _QTY_WORD.match(w))


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def fuzzy_score(a: str, b: str) -> float:
    """0 to 100: the higher of the plain and sorted-words ratios on quantity-free keys."""
    ka, kb = _fuzzy_key(a), _fuzzy_key(b)
    if not ka or not kb:
        return 0.0
    plain = max(_ratio(ka, kb), _ratio(kb, ka))
    sa, sb = " ".join(sorted(ka.split())), " ".join(sorted(kb.split()))
    ordered = max(_ratio(sa, sb), _ratio(sb, sa))
    return round(100.0 * max(plain, ordered), 6)


# --- reading the catalog ------------------------------------------------------------------------


@dataclass(frozen=True)
class _Catalog:
    items: tuple[str, ...]
    aliases: Mapping[str, str]  # name_key -> item (confirmed, not deleted, item exists)
    targets: tuple[tuple[str, str], ...]  # (name to fuzzy-match against, item)


def _catalog(conn: sqlite3.Connection) -> _Catalog:
    items = tuple(str(r[0]) for r in conn.execute("SELECT item FROM items ORDER BY item"))
    known = set(items)
    aliases: dict[str, str] = {}
    alias_targets: list[tuple[str, str]] = []
    rows = conn.execute(
        "SELECT raw_name, item FROM item_aliases "
        "WHERE deleted = 0 AND confirmed_at IS NOT NULL ORDER BY raw_name"
    )
    for raw_name, item in rows:
        if item not in known:
            continue
        aliases.setdefault(name_key(str(raw_name)), str(item))
        alias_targets.append((str(raw_name), str(item)))
    targets = tuple((i, i) for i in items) + tuple(alias_targets)
    return _Catalog(items, aliases, targets)


def _fuzzy(raw: str, targets: Sequence[tuple[str, str]]) -> tuple[str, float] | None:
    best = 0.0
    best_items: set[str] = set()
    for name, item in targets:
        score = fuzzy_score(raw, name)
        if score > best:
            best, best_items = score, {item}
        elif score == best:
            best_items.add(item)
    if best >= FUZZY_MIN and len(best_items) == 1:
        return next(iter(best_items)), best
    return None


def _local(raw: str, catalog: _Catalog) -> Match | None:
    item = catalog.aliases.get(name_key(raw))
    if item is not None:
        return Match(raw, item, "alias", None)
    hit = _fuzzy(raw, catalog.targets)
    if hit is not None:
        return Match(raw, hit[0], "fuzzy", hit[1])
    return None


def fuzzy_match(raw: str, items: Sequence[str]) -> tuple[str, float] | None:
    """Fuzzy match against item names alone (no aliases): the eval baseline (tech-design 16.7)."""
    return _fuzzy(raw, [(i, i) for i in items])


# --- the model step -----------------------------------------------------------------------------

Caller = Callable[..., Any]


def _output_format(items: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {
                "answers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name_index": {"type": "integer"},
                            "item": {
                                "anyOf": [
                                    {"type": "string", "enum": list(items)},
                                    {"type": "null"},
                                ]
                            },
                        },
                        "required": ["name_index", "item"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["answers"],
            "additionalProperties": False,
        },
    }


def _messages(raw_names: Sequence[str], items: Sequence[str]) -> list[dict[str, Any]]:
    # Untrusted bill text goes only here, as one JSON data block; never in the system prompt.
    data = json.dumps({"catalog_items": list(items), "raw_names": list(raw_names)})
    # Escape angle brackets so a bill name can't close the data block (still valid JSON).
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    return [{"role": "user", "content": f"<data>\n{data}\n</data>"}]


def _parse(message: Any, n: int, known: set[str]) -> list[str | None]:
    out: list[str | None] = [None] * n
    if getattr(message, "stop_reason", None) in ("refusal", "max_tokens"):
        return out
    text = "".join(
        getattr(b, "text", "") or ""
        for b in getattr(message, "content", None) or []
        if getattr(b, "type", None) == "text"
    )
    try:
        payload = json.loads(text)
    except ValueError:
        return out
    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, list):
        return out
    seen: set[int] = set()
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        index, item = answer.get("name_index"), answer.get("item")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < n:
            continue
        if index in seen:
            continue  # first answer per index wins
        seen.add(index)
        if isinstance(item, str) and item in known:
            out[index] = item
    return out


def suggest_items(call: Caller, raw_names: Sequence[str], items: Sequence[str]) -> list[str | None]:
    """One model call for at most BATCH_MAX names; one catalog item (or None) per name.

    `call(messages, output_format=...)` returns an `LLMResult` (`llm.call` bound to the
    normalization purpose and prompt, or the eval runner's `CaseCall`). Errors from `call`
    (CapExceeded, LLMError) are raised to the caller.
    """
    names = list(raw_names)
    if not names:
        return []
    if len(names) > BATCH_MAX:
        raise ValueError(f"at most {BATCH_MAX} names per call")
    catalog = list(items)
    if not catalog:
        return [None] * len(names)
    result = call(_messages(names, catalog), output_format=_output_format(catalog))
    return _parse(result.message, len(names), set(catalog))


# --- public entry points ------------------------------------------------------------------------


def normalize_names(
    conn: sqlite3.Connection,
    raw_names: Sequence[str],
    *,
    llm: app_llm.LLM | None = None,
    run_id: int | None = None,
) -> list[Match]:
    """One Match per name, in input order. Reads only; never writes a row."""
    names = list(raw_names)
    catalog = _catalog(conn)
    found: list[Match | None] = [_local(n, catalog) for n in names]

    if llm is not None and run_id is not None and catalog.items:
        pending: dict[str, str] = {}  # name_key -> first raw name with that key
        for raw, match in zip(names, found, strict=True):
            if match is None:
                pending.setdefault(name_key(raw), raw)
        suggested: dict[str, str] = {}

        def call(messages: Any, output_format: Any = None) -> Any:
            return llm.call(
                purpose=PURPOSE,
                prompt=PROMPT,
                run_id=run_id,
                messages=messages,
                output_format=output_format,
            )

        keys = list(pending)
        for start in range(0, len(keys), BATCH_MAX):
            batch = keys[start : start + BATCH_MAX]
            try:
                answers = suggest_items(call, [pending[k] for k in batch], catalog.items)
            except app_llm.LLMError:  # CapExceeded included: those names stay unmatched
                continue
            for key, item in zip(batch, answers, strict=True):
                if item is not None:
                    suggested[key] = item
        for i, raw in enumerate(names):
            if found[i] is None and name_key(raw) in suggested:
                found[i] = Match(raw, suggested[name_key(raw)], "model", None)

    return [
        m if m is not None else Match(raw, None, "none", None)
        for raw, m in zip(names, found, strict=True)
    ]


def confirm_alias(conn: sqlite3.Connection, raw_name: str, item: str) -> None:
    """Save a confirmed alias. The only writer of item_aliases; never commits."""
    name = raw_name.strip()
    if not name:
        raise ValueError("raw_name is empty")
    if conn.execute("SELECT 1 FROM items WHERE item = ?", (item,)).fetchone() is None:
        raise ValueError("item is not in the catalog")
    key = name_key(name)
    if not key:
        raise ValueError("raw_name has no letters or digits")
    others = [
        str(r[0])
        for r in conn.execute("SELECT raw_name FROM item_aliases WHERE deleted = 0")
        if str(r[0]) != name and name_key(str(r[0])) == key
    ]
    for other in others:
        conn.execute("UPDATE item_aliases SET deleted = 1 WHERE raw_name = ?", (other,))
    conn.execute(
        "INSERT INTO item_aliases (raw_name, item, confirmed_at, deleted) VALUES (?, ?, ?, 0) "
        "ON CONFLICT (raw_name) DO UPDATE SET item = excluded.item, "
        "confirmed_at = excluded.confirmed_at, deleted = 0",
        (name, item, clock.now().isoformat()),
    )


def fill_purchase_items(
    conn: sqlite3.Connection,
    purchase_id: int,
    *,
    llm: app_llm.LLM | None = None,
    run_id: int | None = None,
) -> list[tuple[int, Match]]:
    """Set `item` on the purchase's unmatched lines that hit an alias or fuzzy match.

    Returns (line_id, match) for every line that had no item, in line order, model
    suggestions included (for the bill reply). Never commits.
    """
    lines = [
        (int(r[0]), str(r[1]))
        for r in conn.execute(
            "SELECT id, raw_name FROM purchase_lines "
            "WHERE purchase_id = ? AND item IS NULL ORDER BY id",
            (purchase_id,),
        )
    ]
    matches = normalize_names(conn, [raw for _, raw in lines], llm=llm, run_id=run_id)
    out: list[tuple[int, Match]] = []
    for (line_id, _), match in zip(lines, matches, strict=True):
        if match.source in ("alias", "fuzzy"):
            conn.execute(
                "UPDATE purchase_lines SET item = ? WHERE id = ? AND item IS NULL",
                (match.item, line_id),
            )
        out.append((line_id, match))
    return out
