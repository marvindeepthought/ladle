"""I2 Item normalization (GitHub issue #19, specs/issues.md I2).

Criterion (prd 12, Intake):
    I3  Unit: alias "Tmt Hyb 500g (made-up example)" -> tomato; unknown name -> model
        suggestion, not saved as alias until confirmed.

Every test here is named `test_I3_...`. The criterion is checked as prd 5.4 step 3 states the
rule ("exact alias, then fuzzy match (score >= 90 [guess]), then the model suggests an item.
Only a confirmed suggestion becomes an alias"), through the interface contract in
specs/tech-design.md 7.2 (`app/normalize.py`). The tests use only the names it lists:
`name_key`, `fuzzy_score`, `FUZZY_MIN`, `BATCH_MAX`, `Match` (`raw_name`, `item`, `source`,
`score`, `needs_confirmation`), `normalize_names`, `suggest_items`, `confirm_alias`,
`fill_purchase_items`; plus F3's `app.llm` (`LLM`, `start_run`) as 7.1 gives it, F5's
`app.clock.frozen`, and the tech-design 4 tables `items`, `item_aliases`, `purchases`,
`purchase_lines`, `llm_calls` and `events`.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Database: built by booting the F1 app on a temp file, as the F3 tests do, so every
  migration is applied. Seed rows are written straight into the tables.
- The model is reached through a real `app.llm.LLM` with a fake client (the two methods of
  7.1), so the request the tests read is the one prod would send, and the prompt file
  `app/prompts/normalize_items.md` must exist. No key is read and no network is used.
- The model's answer shape: 7.2 fixes each answer as `{"name_index", "item"}` but not the
  wrapper. The fake reads the `output_format` schema it is sent: a top-level array is
  answered with the list; an object is answered with the list under its one array property.
- Which raw name a `name_index` points at: the fake takes the raw names in the order they
  appear in the user message's JSON data block (each found as its JSON string), index 0
  first. 7.2 says the raw names go there as one JSON data block; it does not fix the layout.
- The quantity words used are single tokens such as `500g` (7.2 lists them), so the tests do
  not depend on how a split `500 g` is read.

Every name, item and store below is invented for these tests; no household data.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

DB_ENV = "LADLE_DB_PATH"
SONNET = "claude-sonnet-5-5"
FIXED_NOW = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)  # Sun 13 Dec 2026, 21:00 IST

# Synthetic catalog. "spinach leafs" and "spinach leafy" exist to make a fuzzy tie.
ITEMS = [
    # item, category, shelf_days, perishable, always_stocked
    ("tomato", "veg", 5, 1, 0),
    ("onion", "veg", 20, 0, 1),
    ("curd", "dairy", 3, 1, 0),
    ("toor dal", "staple", 180, 0, 1),
    ("spinach leafs", "veg", 2, 1, 0),
    ("spinach leafy", "veg", 2, 1, 0),
]
ITEM_NAMES = [row[0] for row in ITEMS]

ALIAS_RAW = "Tmt Hyb 500g"  # prd I3's made-up example; a confirmed alias for tomato
UNKNOWN_RAW = "Zq Mystery Pack"  # far from every item and alias: fuzzy cannot match it


# ---------------------------------------------------------------------------------------------
# Fake model client (tech-design 7.1: count_tokens and create)


class FakeAPIError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _user_text(request: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in request.get("messages") or []:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                text = block.get("text") if isinstance(block, dict) else getattr(block, "text", "")
                parts.append(text or "")
    return "\n".join(parts)


def _system_text(request: dict[str, Any]) -> str:
    system = request.get("system")
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "".join(
            (b.get("text") if isinstance(b, dict) else getattr(b, "text", "")) or "" for b in system
        )
    return ""


def _schema_of(request: dict[str, Any]) -> dict[str, Any]:
    config = request.get("output_config") or {}
    fmt = config.get("format") if isinstance(config, dict) else None
    if fmt is None:
        fmt = request.get("output_format")
    if not isinstance(fmt, dict) or fmt.get("type") != "json_schema":
        pytest.fail(
            "I3: the normalization request carries no json_schema output format "
            "(tech-design 7.2: output_format={'type': 'json_schema', 'schema': ...})"
        )
    schema = fmt.get("schema")
    assert isinstance(schema, dict), "I3: output_format has no schema object"
    return schema


def _wrap(schema: dict[str, Any], answers: list[dict[str, Any]]) -> Any:
    if schema.get("type") == "array":
        return answers
    if schema.get("type") == "object":
        arrays = [
            k for k, v in (schema.get("properties") or {}).items() if v.get("type") == "array"
        ]
        if len(arrays) == 1:
            return {arrays[0]: answers}
    pytest.fail(
        "I3: the output schema is neither an array of answers nor an object with one array "
        f"property of answers (tech-design 7.2); top-level keys: {sorted(schema)}"
    )


def _names_in_order(text: str, known: list[str]) -> list[str]:
    found = [(text.find(json.dumps(n)), n) for n in dict.fromkeys(known)]
    return [n for pos, n in sorted(found) if pos >= 0]


Answerer = Callable[[list[str]], list[dict[str, Any]]]


@dataclass
class FakeModel:
    """Stands in for the Anthropic client. `suggest` maps raw name -> suggested item (or None).

    `answerer`, when set, builds the raw answer list from the names the request holds.
    `text` replaces the JSON answer. `error` is raised by create. `stop_reason` is returned.
    """

    known: list[str]
    suggest: dict[str, str | None] = field(default_factory=dict)
    answerer: Answerer | None = None
    text: str | None = None
    error: BaseException | None = None
    stop_reason: str = "end_turn"
    created: list[dict[str, Any]] = field(default_factory=list)
    batches: list[list[str]] = field(default_factory=list)

    @property
    def messages(self) -> FakeModel:
        return self

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        return SimpleNamespace(input_tokens=400)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        if self.error is not None:
            raise self.error
        names = _names_in_order(_user_text(request), self.known)
        self.batches.append(names)
        if self.text is not None:
            text = self.text
        else:
            if self.answerer is not None:
                answers = self.answerer(names)
            else:
                answers = [
                    {"name_index": i, "item": self.suggest.get(n)} for i, n in enumerate(names)
                ]
            text = json.dumps(_wrap(_schema_of(request), answers))
        return SimpleNamespace(
            id="msg_fake",
            type="message",
            role="assistant",
            model=SONNET,
            content=[SimpleNamespace(type="text", text=text)],
            stop_reason=self.stop_reason,
            stop_sequence=None,
            usage=SimpleNamespace(
                input_tokens=400,
                output_tokens=60,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


# ---------------------------------------------------------------------------------------------
# Environment: migrated temp DB, seeded catalog, fresh app modules


@dataclass
class Env:
    db_path: Path
    conn: sqlite3.Connection
    llm_mod: ModuleType
    clock: ModuleType

    def llm(self, client: FakeModel) -> Any:
        return self.llm_mod.LLM(self.db_path, client, now=lambda: FIXED_NOW)

    def aliases(self) -> dict[str, tuple[Any, ...]]:
        rows = self.conn.execute("SELECT raw_name, item, confirmed_at, deleted FROM item_aliases")
        return {r[0]: (r[1], r[2], r[3]) for r in rows}

    def count(self, table: str) -> int:
        return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608

    def llm_rows(self) -> list[sqlite3.Row]:
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            return list(c.execute("SELECT * FROM llm_calls ORDER BY id"))


def _import(name: str, what: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"I3: cannot import {name} ({what}): {exc!r}")


def normalize() -> ModuleType:
    return _import("app.normalize", "the normalization module, tech-design 7.2")


def _seed(conn: sqlite3.Connection, *, items: bool = True) -> None:
    if items:
        conn.executemany(
            "INSERT INTO items (item, category, shelf_days, perishable, always_stocked) "
            "VALUES (?, ?, ?, ?, ?)",
            ITEMS,
        )
        conn.executemany(
            "INSERT INTO item_aliases (raw_name, item, confirmed_at, deleted) VALUES (?, ?, ?, ?)",
            [
                (ALIAS_RAW, "tomato", "2026-12-01T05:00:00+00:00", 0),
                ("Qq Unconf Thing", "curd", None, 0),  # never confirmed: must be ignored
                ("Qq Deleted Thing", "onion", "2026-12-01T05:00:00+00:00", 1),  # flagged deleted
            ],
        )
    conn.commit()


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, items: bool) -> Iterator[Env]:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    db_path = tmp_path / "ladle.db"
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    main = _import("app.main", "the F1 app, used to migrate the temp DB")
    from fastapi.testclient import TestClient

    with TestClient(main.app):
        pass  # startup applies every migration
    llm_mod = _import("app.llm", "F3")
    clock = _import("app.clock", "F5")
    conn = sqlite3.connect(db_path)
    try:
        _seed(conn, items=items)
        yield Env(db_path, conn, llm_mod, clock)
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    yield from _boot(tmp_path, monkeypatch, items=True)


@pytest.fixture
def empty_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    yield from _boot(tmp_path, monkeypatch, items=False)


def _sources(matches: list[Any]) -> list[tuple[str, str | None, str]]:
    return [(m.raw_name, m.item, m.source) for m in matches]


# ---------------------------------------------------------------------------------------------
# Keys and fuzzy score (7.2)


def test_I3_name_key_and_fuzzy_score() -> None:
    norm = normalize()
    assert norm.name_key("Tmt  Hyb, 500g") == norm.name_key("tmt hyb 500g"), (
        "I3: case, punctuation and repeated spaces must not change the key (tech-design 7.2)"
    )
    assert norm.name_key("  Tmt Hyb 500g  ") == "tmt hyb 500g"
    assert norm.name_key("Tmt Hyb 500g") != norm.name_key("Tmt Hyb 1kg"), (
        "I3: quantity words are kept in the key used for the exact alias match"
    )
    assert norm.FUZZY_MIN == 90, "I3: fuzzy threshold is 90 (prd 5.4, tech-design 7.2)"
    assert norm.BATCH_MAX == 25, "I3: model batches hold at most 25 names (tech-design 7.2)"

    s = norm.fuzzy_score("Tomatto", "tomato")
    assert 0 <= s <= 100 and s >= 90, f"I3: a one-letter slip scores >= 90, got {s}"
    assert norm.fuzzy_score("tomato", "Tomatto") == pytest.approx(s), "I3: fuzzy_score is symmetric"
    assert norm.fuzzy_score("red onion", "Onion Red") == pytest.approx(100), (
        "I3: word order does not matter (sorted-words ratio)"
    )
    assert norm.fuzzy_score("Onion 500g", "onion") == pytest.approx(100), (
        "I3: quantity words are dropped for fuzzy matching"
    )
    assert norm.fuzzy_score("Zq Mystery Pack", "curd") < 90


# ---------------------------------------------------------------------------------------------
# Alias -> item (the first half of I3)


def test_I3_confirmed_alias_maps_raw_name_to_item(env: Env) -> None:
    norm = normalize()
    client = FakeModel(known=[ALIAS_RAW, "TMT  hyb, 500G"])
    llm = env.llm(client)
    run_id = llm.start_run("intake")
    before = env.conn.total_changes

    matches = norm.normalize_names(env.conn, [ALIAS_RAW, "TMT  hyb, 500G"], llm=llm, run_id=run_id)

    assert _sources(matches) == [
        (ALIAS_RAW, "tomato", "alias"),
        ("TMT  hyb, 500G", "tomato", "alias"),
    ], "I3: a confirmed alias (same name key) maps the raw name to its item"
    for m in matches:
        assert m.score is None, "I3: an exact alias match has score None (tech-design 7.2)"
        assert m.needs_confirmation is False
    assert client.created == [], "I3: names matched by alias never reach the model"
    assert env.conn.total_changes == before, "I3: normalize_names only reads"


def test_I3_unconfirmed_or_deleted_alias_is_not_used(env: Env) -> None:
    norm = normalize()
    matches = norm.normalize_names(env.conn, ["Qq Unconf Thing", "Qq Deleted Thing"])
    assert _sources(matches) == [
        ("Qq Unconf Thing", None, "none"),
        ("Qq Deleted Thing", None, "none"),
    ], (
        "I3: an alias row never confirmed, or flagged deleted, is not used, neither exactly nor "
        "by fuzzy match; with no model the names stay unmatched"
    )
    assert all(m.needs_confirmation is False for m in matches)


def test_I3_fuzzy_match_against_items_and_aliases(env: Env) -> None:
    norm = normalize()
    client = FakeModel(known=["Tomatto 500g", "Tmtt Hyb 500g"])
    llm = env.llm(client)
    run_id = llm.start_run("intake")

    matches = norm.normalize_names(
        env.conn, ["Tomatto 500g", "Tmtt Hyb 500g"], llm=llm, run_id=run_id
    )

    assert _sources(matches) == [
        ("Tomatto 500g", "tomato", "fuzzy"),
        ("Tmtt Hyb 500g", "tomato", "fuzzy"),
    ], "I3: a close name matches an item name, or a confirmed alias's item, by fuzzy score"
    for m in matches:
        assert m.score is not None and m.score >= 90
        assert m.needs_confirmation is False
    assert client.created == [], "I3: fuzzy matches never reach the model"


def test_I3_fuzzy_tie_between_items_goes_to_model(env: Env) -> None:
    norm = normalize()
    # "spinach leaf" scores the same (96) against "spinach leafs" and "spinach leafy".
    alone = norm.normalize_names(env.conn, ["spinach leaf"])
    assert _sources(alone) == [("spinach leaf", None, "none")], (
        "I3: a tie between two items at the best fuzzy score is not a match"
    )

    client = FakeModel(known=["spinach leaf"], suggest={"spinach leaf": "spinach leafy"})
    llm = env.llm(client)
    matches = norm.normalize_names(
        env.conn, ["spinach leaf"], llm=llm, run_id=llm.start_run("intake")
    )
    assert _sources(matches) == [("spinach leaf", "spinach leafy", "model")]
    assert len(client.created) == 1


# ---------------------------------------------------------------------------------------------
# Unknown name -> model suggestion, not an alias until confirmed (the second half of I3)


def test_I3_unknown_name_gets_model_suggestion_not_saved_until_confirmed(env: Env) -> None:
    norm = normalize()
    client = FakeModel(known=[UNKNOWN_RAW], suggest={UNKNOWN_RAW: "curd"})
    llm = env.llm(client)
    run_id = llm.start_run("intake")
    aliases_before = env.aliases()
    events_before = env.count("events")
    changes_before = env.conn.total_changes

    matches = norm.normalize_names(env.conn, [UNKNOWN_RAW], llm=llm, run_id=run_id)

    assert len(matches) == 1
    m = matches[0]
    assert (m.raw_name, m.item, m.source) == (UNKNOWN_RAW, "curd", "model"), (
        "I3: a name no alias or fuzzy match knows gets the model's suggestion"
    )
    assert m.needs_confirmation is True, "I3: a model suggestion needs a household confirmation"

    # The model request: one call, the normalization purpose and prompt, raw names as data.
    assert len(client.created) == 1, "I3: one model call for one bill's unmatched names"
    request = client.created[0]
    assert UNKNOWN_RAW not in _system_text(request), (
        "I3: raw names are untrusted bill text and never go in the system prompt (7.2, 16.5)"
    )
    user = _user_text(request)
    assert json.dumps(UNKNOWN_RAW) in user, "I3: the raw name goes in the user message's JSON"
    for item in ITEM_NAMES:
        assert json.dumps(item) in user, f"I3: catalog item {item!r} missing from the data block"
    rows = env.llm_rows()
    assert [(r["purpose"], r["prompt_name"], r["run_id"]) for r in rows] == [
        ("normalization", "normalize_items", run_id)
    ], "I3: the call goes through llm.call with purpose normalization, prompt normalize_items"

    # Not saved: no alias row, no event, nothing written on the caller's connection.
    assert env.aliases() == aliases_before, "I3: a model suggestion is never saved as an alias"
    assert env.count("events") == events_before, "I3: normalization writes no event (7.2)"
    assert env.conn.total_changes == changes_before, "I3: normalize_names only reads"
    again = norm.normalize_names(env.conn, [UNKNOWN_RAW])
    assert _sources(again) == [(UNKNOWN_RAW, None, "none")], (
        "I3: before confirmation the suggestion is not remembered"
    )

    # Confirmed: now it is an alias.
    with env.clock.frozen(FIXED_NOW):
        norm.confirm_alias(env.conn, UNKNOWN_RAW, "curd")
    env.conn.commit()
    item, confirmed_at, deleted = env.aliases()[UNKNOWN_RAW]
    assert (item, deleted) == ("curd", 0)
    assert confirmed_at is not None
    stamp = datetime.fromisoformat(str(confirmed_at).replace("Z", "+00:00"))
    assert stamp == FIXED_NOW, f"I3: confirmed_at is clock.now() in UTC, got {confirmed_at!r}"

    after = norm.normalize_names(env.conn, [UNKNOWN_RAW])
    assert _sources(after) == [(UNKNOWN_RAW, "curd", "alias")], (
        "I3: once confirmed, the suggestion is an alias"
    )
    assert after[0].needs_confirmation is False


def test_I3_model_answer_is_rechecked_in_code(env: Env) -> None:
    norm = normalize()
    names = ["Zq Alpha Pack", "Zq Beta Pack", "Zq Gamma Pack", "Zq Delta Pack"]

    def answerer(sent: list[str]) -> list[dict[str, Any]]:
        idx = {n: i for i, n in enumerate(sent)}
        return [
            {"name_index": idx["Zq Alpha Pack"], "item": "dragonfruit"},  # not in items
            {"name_index": idx["Zq Beta Pack"], "item": "curd"},
            {"name_index": idx["Zq Beta Pack"], "item": "onion"},  # first answer per index wins
            {"name_index": idx["Zq Gamma Pack"], "item": None},  # the model says: not an item
            {"name_index": 99, "item": "tomato"},  # out of range
            # Delta gets no answer at all.
        ]

    client = FakeModel(known=names, answerer=answerer)
    llm = env.llm(client)
    aliases_before = env.aliases()

    matches = norm.normalize_names(env.conn, names, llm=llm, run_id=llm.start_run("intake"))

    assert _sources(matches) == [
        ("Zq Alpha Pack", None, "none"),
        ("Zq Beta Pack", "curd", "model"),
        ("Zq Gamma Pack", None, "none"),
        ("Zq Delta Pack", None, "none"),
    ], "I3: only an answer naming a catalog item for a sent name counts; the first one wins"
    assert [m.needs_confirmation for m in matches] == [False, True, False, False]
    assert env.aliases() == aliases_before


@pytest.mark.parametrize(
    "failure",
    ["refusal", "max_tokens", "not_json", "api_error", "run_cap"],
)
def test_I3_model_failure_leaves_names_unmatched(env: Env, failure: str) -> None:
    norm = normalize()
    names = [ALIAS_RAW, UNKNOWN_RAW]
    client = FakeModel(known=names, suggest={UNKNOWN_RAW: "curd"})
    if failure in ("refusal", "max_tokens"):
        client.stop_reason = failure
    elif failure == "not_json":
        client.text = "curd, I think"
    elif failure == "api_error":
        client.error = FakeAPIError(500, "synthetic server error")
    llm = env.llm(client)
    if failure == "run_cap":
        run_id = llm.start_run("test", cap_usd=0.0001)  # below one call's estimate
    else:
        run_id = llm.start_run("intake")
    aliases_before = env.aliases()

    matches = norm.normalize_names(env.conn, names, llm=llm, run_id=run_id)

    assert _sources(matches) == [
        (ALIAS_RAW, "tomato", "alias"),
        (UNKNOWN_RAW, None, "none"),
    ], f"I3: on {failure} the model's names are unmatched; nothing is raised; aliases still work"
    if failure == "run_cap":
        assert client.created == [], "I3: a call past the run cap is never sent"
    assert env.aliases() == aliases_before


def test_I3_no_model_without_llm(env: Env) -> None:
    norm = normalize()
    without = norm.normalize_names(env.conn, [UNKNOWN_RAW])
    assert _sources(without) == [(UNKNOWN_RAW, None, "none")], (
        "I3: without llm, an unmatched name is 'none'"
    )


def test_I3_no_model_with_empty_catalog(empty_env: Env) -> None:
    # Own test, not combined with `env`: both fixtures share pytest's tmp_path, so using
    # them together would point empty_env at the DB env already seeded with items.
    assert empty_env.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    norm = normalize()
    client = FakeModel(known=[UNKNOWN_RAW], suggest={UNKNOWN_RAW: "curd"})
    llm = empty_env.llm(client)
    matches = norm.normalize_names(
        empty_env.conn, [UNKNOWN_RAW], llm=llm, run_id=llm.start_run("intake")
    )
    assert _sources(matches) == [(UNKNOWN_RAW, None, "none")]
    assert client.created == [], "I3: with an empty catalog the model is not asked"


def test_I3_unmatched_names_deduplicated_and_batched(env: Env) -> None:
    norm = normalize()
    letters = "abcdefghijklmnopqrstuvwxyz"
    distinct = [f"Zq Thing {c}{c}" for c in letters]
    distinct += [f"Zq Other {c}" for c in "pqrs"]  # 30 distinct unknown names
    dup = distinct[3].upper().replace(" ", "  ")  # same name key as distinct[3]
    names = [*distinct[:10], dup, *distinct[10:]]
    client = FakeModel(known=[*distinct, dup], suggest={n: "curd" for n in [*distinct, dup]})
    llm = env.llm(client)

    matches = norm.normalize_names(env.conn, names, llm=llm, run_id=llm.start_run("intake"))

    assert [m.raw_name for m in matches] == names, "I3: one Match per input name, in input order"
    assert all((m.item, m.source) == ("curd", "model") for m in matches)
    assert len(client.created) == 2, "I3: 30 unmatched names go in 2 calls (at most 25 each)"
    assert all(len(b) <= 25 for b in client.batches)
    sent = [n for b in client.batches for n in b]
    assert len(sent) == 30, f"I3: names with the same key are sent once: {len(sent)} sent"
    assert not (distinct[3] in sent and dup in sent)


def test_I3_suggest_items_is_the_model_step_alone(env: Env) -> None:
    norm = normalize()
    names = ["Zq Alpha Pack", "Zq Beta Pack", "Zq Gamma Pack"]
    fake = FakeModel(
        known=names,
        suggest={"Zq Alpha Pack": "onion", "Zq Beta Pack": None, "Zq Gamma Pack": "toor dal"},
    )
    seen: list[dict[str, Any]] = []

    def call(messages: list[dict[str, Any]], output_format: Any = None, **kw: Any) -> Any:
        request = {"messages": messages, "output_format": output_format}
        seen.append(request)
        return SimpleNamespace(message=fake.create(**request), call_id=1, cost_usd=0.0)

    result = norm.suggest_items(call, names, ITEM_NAMES)
    assert result == ["onion", None, "toor dal"], "I3: one suggestion (or None) per name, in order"
    assert len(seen) == 1, "I3: suggest_items makes one call"


# ---------------------------------------------------------------------------------------------
# confirm_alias: the only writer of item_aliases


def test_I3_confirm_alias_checks_input_and_keeps_one_item_per_key(env: Env) -> None:
    norm = normalize()
    before = env.aliases()
    with pytest.raises(ValueError):
        norm.confirm_alias(env.conn, "Zq Mystery Pack", "dragonfruit")  # not a row of items
    with pytest.raises(ValueError):
        norm.confirm_alias(env.conn, "   ", "curd")
    env.conn.commit()
    assert env.aliases() == before, "I3: a refused confirmation writes nothing"

    with env.clock.frozen(FIXED_NOW):
        norm.confirm_alias(env.conn, "  tmt HYB 500g ", "onion")
        norm.confirm_alias(env.conn, "Qq Unconf Thing", "toor dal")
    rows = env.aliases()
    assert rows["tmt HYB 500g"][0] == "onion" and rows["tmt HYB 500g"][2] == 0, (
        "I3: the trimmed raw name is stored with the confirmed item"
    )
    assert rows[ALIAS_RAW][2] == 1, "I3: another row with the same name key is flagged deleted"
    assert rows["Qq Unconf Thing"][0] == "toor dal" and rows["Qq Unconf Thing"][1] is not None
    matches = norm.normalize_names(env.conn, [ALIAS_RAW, "Qq Unconf Thing"])
    assert _sources(matches) == [
        (ALIAS_RAW, "onion", "alias"),
        ("Qq Unconf Thing", "toor dal", "alias"),
    ]

    env.conn.rollback()
    assert env.aliases() == before, (
        "I3: confirm_alias runs in the caller's transaction and never commits"
    )


# ---------------------------------------------------------------------------------------------
# fill_purchase_items: bill lines get alias and fuzzy items; suggestions are only returned


def _purchase(
    conn: sqlite3.Connection, lines: list[tuple[str, str | None]]
) -> tuple[int, list[int]]:
    cur = conn.execute(
        "INSERT INTO purchases (source, store, purchased_on, total, state, deleted) "
        "VALUES ('photo', 'Synthetic Store', '2026-12-12', 200.0, 'extracted', 0)"
    )
    purchase_id = int(cur.lastrowid or 0)
    ids = []
    for raw, item in lines:
        cur = conn.execute(
            "INSERT INTO purchase_lines (purchase_id, raw_name, item, qty, unit, price, category) "
            "VALUES (?, ?, ?, 1, 'pc', 50.0, 'veg')",
            (purchase_id, raw, item),
        )
        ids.append(int(cur.lastrowid or 0))
    conn.commit()
    return purchase_id, ids


def test_I3_fill_purchase_items_sets_only_alias_and_fuzzy_items(env: Env) -> None:
    norm = normalize()
    purchase_id, ids = _purchase(
        env.conn,
        [(ALIAS_RAW, None), (UNKNOWN_RAW, None), ("Zq Preset Line", "onion"), ("Tomatto", None)],
    )
    client = FakeModel(known=[UNKNOWN_RAW, "Zq Preset Line"], suggest={UNKNOWN_RAW: "curd"})
    llm = env.llm(client)
    aliases_before = env.aliases()
    events_before = env.count("events")

    result = norm.fill_purchase_items(
        env.conn, purchase_id, llm=llm, run_id=llm.start_run("intake")
    )

    got = [(line_id, m.raw_name, m.item, m.source) for line_id, m in result]
    assert got == [
        (ids[0], ALIAS_RAW, "tomato", "alias"),
        (ids[1], UNKNOWN_RAW, "curd", "model"),
        (ids[3], "Tomatto", "tomato", "fuzzy"),
    ], "I3: every line without an item comes back with its match, in line order"
    items = dict(
        env.conn.execute(
            "SELECT id, item FROM purchase_lines WHERE purchase_id = ?", (purchase_id,)
        ).fetchall()
    )
    assert items == {ids[0]: "tomato", ids[1]: None, ids[2]: "onion", ids[3]: "tomato"}, (
        "I3: alias and fuzzy matches set the line's item; a model suggestion does not; a line "
        "that already has an item is left alone"
    )
    assert all("Zq Preset Line" not in b for b in client.batches)
    assert env.aliases() == aliases_before, "I3: filling a bill never saves an alias"
    assert env.count("events") == events_before, "I3: normalization writes no event (7.2)"

    env.conn.rollback()
    after = dict(
        env.conn.execute(
            "SELECT id, item FROM purchase_lines WHERE purchase_id = ?", (purchase_id,)
        ).fetchall()
    )
    assert after[ids[0]] is None and after[ids[3]] is None, (
        "I3: fill_purchase_items runs in the caller's transaction and never commits"
    )
