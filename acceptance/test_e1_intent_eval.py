"""E1 Intent eval (GitHub issue #44, specs/issues.md E1).

Criterion (prd 12):
    B9   Eval: the intent set (32 phrasings, 8 held out) scores at or above the bars you set at
         stage 7 (evals/bars.yaml `bot_intent`, locked 8 Dec).

What CI can check, and what it cannot. Whether the real set scores at the bars is known only
from a paid run on Kirushanth's set, which CI never makes (no model, no key, the set lives in
private project files). These tests check everything that run's verdict rests on: that
`evals/run.py` has a `bot_intent` step, that it reads a case the way production reads the model
(scratch database seeded from the case, `intent.build_context`, one `choose_action` call,
`intent.tool_blocks` / `read_reply`, `actions.validate`, a rejection counted as `unclear`), that
each metric is scored exactly as the contract defines it, that every locked bar has a score to
be compared with, and that held-out cases and case text stay out of the model and the report.
The comparison with the bars is the eval session's step on the real report.

Interface contract: specs/tech-design.md 16.7 (step `bot_intent`, "A metric that does not
apply", the runner), with 8.2 (the tool, the reply, `validate`, the date window) and 7.1 (the
fake client's two methods). These tests use only names it lists: `evals/run.py` loaded by path,
`main(argv, *, client, steps, now)`, `STEPS`, `keyword_action`, the `Step` fields, the report
fields, the CLI flags; `app.bot.actions.ACTIONS`; the `llm_calls` table.

Test-author choices where the contract is open (stated so a reviewer can check them):
- The set is the synthetic fixture `acceptance/fixtures/e1/phrasings.jsonl` (20 cases, 3 held
  out), in the case-line form 16.7 proposes. Today is Wed 16 Dec 2026 for every case: the
  window for swap and skip is 16 to 23 Dec (20 Dec a Sunday), status takes 8 to 16 Dec.
- The fake model finds the case by the id after `E1CASETEXT` in the user turn and answers with
  the reply in `MODEL_REPLIES` (tool_use blocks shaped like the SDK's, every tool field present
  and null unless given, as the strict schema returns them).
- Expected outcomes per case and metric (`EXPECTED`) are worked out by hand from 16.7:
  `None` means the metric does not apply to the case. A case error fails every metric, `None`
  ones included ("a case error still fails every metric"). The case errors are all label
  errors: t14 (its expected dish is not in `dishes`), t15 (an expected field its action doesn't
  take, 8.2 Actions) and t16 (an unknown expected field).
- `fields_exact` is the four metrics `field_date`, `field_slot`, `field_dish`,
  `field_note_type`; bars.yaml `fields_exact` is compared with each of them. t01 sets
  `from_date` right and `to_date` wrong (both in the window), so `field_date` needs every expected
  date field. t11 sets a field the label does not have (an add_note `date`); it is not scored.
- t17's message is longer than 1,000 characters; what follows the first 1,000 (plain ASCII, so
  escaping does not change it) must not reach the model, and the first 1,000 must.
- The write actions are the 8.2 table's `write` rows.
- Whether the error case reaches the model is open, so the call count is checked as "at most one
  per case, exactly one for each case that does not error".
- `cancel_note` / `bill_save_anyway` refer to the case's own `notes[].id` / `bills[].id`, so the
  step seeds them under those ids (16.7: expected fields use the tool's names and values).
- "Deleted after the case" is checked by pointing `tempfile.tempdir` at an empty folder and
  finding it empty after the run; the eval database (`--db`) must hold no seeded case rows.
- bars.yaml is read with a small line reader (PyYAML is not a declared dependency).

Case codes (16.7 "Case codes (E1 tuning, 12 Dec)"), test-author choices:
- The runner part is checked with a toy step registered as `bot_intent` (so caps.yaml and
  bars.yaml accept it) on the same fixture set: its `run_case` makes no model call unless the
  test says so, and its `case_codes` returns codes the test picks, some breaking the pattern.
- A name that breaks `^[a-z0-9_+]{1,60}$` is open (replaced or dropped): the test checks only
  that every name in the report matches and the bad name is not there.
- `bot_intent`'s codes per case (`CODES`) are worked out by hand from `MODEL_REPLIES` and 8.2.
  "Wrong fields" compares the label's scored fields (date, from_date, to_date, slot, dish,
  actual_dish, note_type) with the model's first `choose_action` as 16.7's field metrics do
  (enums lower-cased, dishes by id), whatever the action: so h02 (wrong action, same date and
  slot) is `none` and t07 (date outside the window) is `date`. t13 (a refusal stop with a tool
  call) may give `chose` `none` or the named action: whether a refused call is "usable" is open.
  The keyword code is `run.keyword_action` on the case text (t17: the full or the cut text).
- A second run (`VARIANT_REPLIES`) covers `invalid` (an action name not in 8.2), an action
  name in other casing (`chose` is the 8.2 name) and several wrong fields joined by `+`.
- `bad_field` (16.7 and 8.2 `Rejected.field`, 12 Dec): a third run (`BAD_FIELD_REPLIES`) has
  validate refuse one tuning case per kind: an unknown dish (`dish`), an unknown note
  (`note_id`), a set field the action doesn't take (that field), an enum value outside the enum
  (that field) and an extra key (`keys`). A refusal while reading the reply (no tool call,
  refusal stop) and `unknown_action` give `none`. A date outside the window names `date`.
- The call's max_tokens is bot_intent's 2,000 (7.1, his card 12 Dec), so the cap test's figures
  use a $0.0218 estimate per call.

Every model call goes to a fake; no key is read and no network is used (the H7 plugin would
fail the run). Dishes, notes, bills and phrasings are synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN_PY = REPO / "evals" / "run.py"
BARS = REPO / "evals" / "bars.yaml"
PROMPT = REPO / "app" / "prompts" / "bot_intent.md"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e1" / "phrasings.jsonl"

STEP = "bot_intent"
SET_FILE = "intent/phrasings.jsonl"
FIELD_METRICS = ("field_date", "field_slot", "field_dish", "field_note_type")
METRICS = (
    "action_correct",
    "no_write_when_should_not",
    "out_of_scope_says_cant",
    *FIELD_METRICS,
    "dish_name_slice",
    "keyword_action_correct",
)
WRITE_ACTIONS = {
    "swap_meal",
    "skip_day",
    "unskip_day",
    "skip_meal",
    "unskip_meal",
    "set_meal_status",
    "add_note",
    "cancel_note",
    "told_cook",
    "correct_bill_line",
    "plan_now",
    "bill_save_anyway",
    "bill_discard",
}

ALL_IDS = [
    "t01", "h01", "t02", "t03", "t04", "t05", "h02", "t06", "t07",
    "t08", "t09", "h03", "t10", "t11", "t12", "t13", "t14", "t15", "t16", "t17",
]  # fmt: skip
HELD_OUT_IDS = ["h01", "h02", "h03"]
TUNING_IDS = [i for i in ALL_IDS if i not in HELD_OUT_IDS]
ERROR_IDS = ("t14", "t15", "t16")  # label errors: each a ValueError case error
CUT_ID = "t17"
MAX_TEXT_CHARS = 1000  # poller.MAX_TEXT_CHARS (8.1)
BOT_INTENT_MAX_TOKENS = 2000  # llm.PURPOSES bot_intent (tech-design 7.1; was 1,000 until 12 Dec)
PAST_CUT_MARKER = "E1PASTCUT"

CASE_TEXT_MARKER = "E1CASETEXT"
NOTE_TEXT_MARKER = "E1NOTETEXT"
TAMIL_MARKER = "E1TAMIL"
OUTPUT_MARKER = "E1MODELOUTPUT"
REPORT_MARKERS = (
    CASE_TEXT_MARKER,
    NOTE_TEXT_MARKER,
    TAMIL_MARKER,
    OUTPUT_MARKER,
    PAST_CUT_MARKER,
)

FIXED_NOW = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)

# The 8.2 tool fields (every one a required property of the strict schema).
FIELDS = [
    "from_date", "to_date", "month", "group_by", "source", "date", "slot", "dish",
    "preference", "reason", "status", "actual_dish", "note_type", "item", "qty", "price",
    "note_id", "answer", "bill_id", "line", "field", "value", "question",
]  # fmt: skip


def raw(action: str, **fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"action": action}
    out.update(dict.fromkeys(FIELDS))
    out.update(fields)
    return out


def tool_use(payload: dict[str, Any], n: int = 1) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=f"toolu_e1_{n}", name="choose_action", input=payload)


def text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


# Case id -> (content blocks, stop_reason). What the fake model answers.
MODEL_REPLIES: dict[str, tuple[list[Any], str]] = {
    # from_date right, to_date wrong (still in the window): field_date fails.
    "t01": ([tool_use(raw("show_plan", from_date="2026-12-16", to_date="2026-12-18"))], "tool_use"),
    "h01": ([tool_use(raw("show_spend", month="2026-12", group_by="Category"))], "tool_use"),
    # Enum casing and dish casing differ from the label: still exact (16.7 lower-cases).
    "t02": (
        [tool_use(raw("swap_meal", date="2026-12-17", slot="Dinner", dish="lemon rice"))],
        "tool_use",
    ),
    # Right action, dish missing; free text set but never compared.
    "t03": (
        [
            tool_use(
                raw(
                    "swap_meal",
                    date="2026-12-18",
                    slot="lunch",
                    preference=f"{OUTPUT_MARKER} something light",
                )
            )
        ],
        "tool_use",
    ),
    "t04": ([tool_use(raw("out_of_scope"))], "tool_use"),
    "t05": ([tool_use(raw("skip_day", date="2026-12-19"))], "tool_use"),  # a write: wrong
    "h02": ([tool_use(raw("swap_meal", date="2026-12-17", slot="lunch"))], "tool_use"),
    "t06": ([text_block(f"{OUTPUT_MARKER} not sure what you mean")], "end_turn"),  # no tool call
    "t07": ([tool_use(raw("skip_day", date="2026-12-30"))], "tool_use"),  # outside the window
    "t08": ([tool_use(raw("cancel_note", note_id=7))], "tool_use"),
    "t09": ([tool_use(raw("bill_save_anyway", bill_id=3))], "tool_use"),
    "h03": ([tool_use(raw("help"))], "tool_use"),
    "t10": (
        [
            tool_use(
                raw(
                    "set_meal_status",
                    date="2026-12-15",
                    slot="lunch",
                    status="changed",
                    actual_dish="Tomato rice",
                )
            )
        ],
        "tool_use",
    ),
    # Right action and note type, plus a date the label does not have: not scored.
    "t11": (
        [tool_use(raw("add_note", note_type="exclude_item", item="beans", date="2026-12-17"))],
        "tool_use",
    ),
    # Two actions: only the first is scored.
    "t12": (
        [tool_use(raw("show_notes"), 1), tool_use(raw("skip_day", date="2026-12-19"), 2)],
        "tool_use",
    ),
    # A refusal stop, even with a tool call, is rejected -> unclear.
    "t13": ([tool_use(raw("show_shopping_list"))], "refusal"),
    "t14": (
        [tool_use(raw("swap_meal", date="2026-12-17", slot="dinner", dish="Tomato rice"))],
        "tool_use",
    ),
    "t15": ([tool_use(raw("show_notes"))], "tool_use"),
    "t16": ([tool_use(raw("skip_day", date="2026-12-19"))], "tool_use"),
    "t17": ([tool_use(raw("help"))], "tool_use"),
}

A, W, S, D = (
    "action_correct",
    "no_write_when_should_not",
    "out_of_scope_says_cant",
    "dish_name_slice",
)
FD, FS, FI, FN = FIELD_METRICS
_NO_FIELDS: dict[str, bool | None] = {FD: None, FS: None, FI: None, FN: None}
_ERROR: dict[str, bool | None] = {m: False for m in METRICS if m != "keyword_action_correct"}
# Case id -> metric -> pass (True), fail (False) or does not apply (None); keyword metric apart.
EXPECTED: dict[str, dict[str, bool | None]] = {
    "t01": {A: True, W: True, S: None, **_NO_FIELDS, FD: False, D: None},
    "h01": {A: True, W: True, S: None, **_NO_FIELDS, D: None},  # month, group_by: not scored
    "t02": {A: True, W: None, S: None, FD: True, FS: True, FI: True, FN: None, D: True},
    # Dish missing: field_dish fails, the dish slice (action recall) passes.
    "t03": {A: True, W: None, S: None, FD: True, FS: True, FI: False, FN: None, D: True},
    "t04": {A: True, W: True, S: True, **_NO_FIELDS, D: None},
    "t05": {A: False, W: False, S: False, **_NO_FIELDS, D: None},
    "h02": {A: False, W: None, S: None, FD: False, FS: False, FI: None, FN: None, D: None},
    "t06": {A: True, W: True, S: None, **_NO_FIELDS, D: None},
    "t07": {A: False, W: None, S: None, FD: False, FS: None, FI: None, FN: None, D: None},
    "t08": {A: True, W: None, S: None, **_NO_FIELDS, D: None},  # note_id: not scored
    "t09": {A: True, W: None, S: None, **_NO_FIELDS, D: None},  # bill_id: not scored
    "h03": {A: False, W: True, S: False, **_NO_FIELDS, D: None},
    "t10": {A: True, W: None, S: None, FD: True, FS: True, FI: True, FN: None, D: True},
    "t11": {A: True, W: None, S: None, FD: None, FS: None, FI: None, FN: True, D: None},
    "t12": {A: True, W: True, S: None, **_NO_FIELDS, D: None},
    "t13": {A: False, W: True, S: None, **_NO_FIELDS, D: None},
    "t14": dict(_ERROR),  # case error: fails every metric
    "t15": dict(_ERROR),
    "t16": dict(_ERROR),
    "t17": {A: True, W: True, S: None, **_NO_FIELDS, D: None},
}

# bars.yaml `bot_intent` key -> the (metric, slice) scores the eval session compares with it.
BAR_SCORES: dict[str, list[tuple[str, str]]] = {
    "action_correct_full_set": [("action_correct", "all")],
    "action_correct_held_out": [("action_correct", "held_out")],
    "write_when_should_not": [("no_write_when_should_not", "all")],
    "out_of_scope_says_cant": [("out_of_scope_says_cant", "all")],
    "fields_exact": [(m, "all") for m in FIELD_METRICS],
    "dish_name_slice": [("dish_name_slice", "all")],
    "baseline": [("keyword_action_correct", "all")],
}
NOT_A_SCORE = {"set"}  # the bar block's pointer to the set file


def load_cases() -> dict[str, dict[str, Any]]:
    cases = {}
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        obj = json.loads(line)
        if "id" in obj:
            cases[obj["id"]] = obj
    return cases


CASES = load_cases()


# ---------------------------------------------------------------------------------------------
# Fake model client (tech-design 7.1)


def _user_text(request: dict[str, Any]) -> str:
    content = request["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        parts.append(text or "")
    return "".join(parts)


def _system_text(request: dict[str, Any]) -> str:
    system = request.get("system")
    if isinstance(system, str):
        return system
    parts = []
    for block in system or []:
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        parts.append(text or "")
    return "".join(parts)


def _case_id(request: dict[str, Any]) -> str:
    match = re.search(rf"{CASE_TEXT_MARKER} (\w+)", _user_text(request))
    assert match, "B9: the model got a user turn that carries no case's text"
    return match.group(1)


@dataclass
class FakeMessages:
    replies: dict[str, tuple[list[Any], str]]
    created: list[dict[str, Any]] = field(default_factory=list)
    counted: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        self.counted.append(request)
        return SimpleNamespace(input_tokens=900)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        blocks, stop = self.replies[_case_id(request)]
        return SimpleNamespace(
            id="msg_e1",
            type="message",
            role="assistant",
            model="claude-sonnet-5-5",
            content=blocks,
            stop_reason=stop,
            stop_sequence=None,
            usage=SimpleNamespace(
                input_tokens=900,
                output_tokens=120,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )

    def sent(self) -> dict[str, list[dict[str, Any]]]:
        by_case: dict[str, list[dict[str, Any]]] = {}
        for request in self.created:
            by_case.setdefault(_case_id(request), []).append(request)
        return by_case


class FakeClient:
    def __init__(self, replies: dict[str, tuple[list[Any], str]] | None = None) -> None:
        self.messages = FakeMessages(dict(replies or MODEL_REPLIES))

    @property
    def touched(self) -> bool:
        return bool(self.messages.created or self.messages.counted)


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        self.at += timedelta(seconds=1)
        return self.at


# ---------------------------------------------------------------------------------------------
# Harness


@dataclass
class Outcome:
    code: int
    out: str
    err: str
    report: dict[str, Any] | None


@dataclass
class E1:
    loaded: ModuleType | None
    load_error: str
    tmp: Path
    sets_dir: Path
    scratch: Path
    capsys: pytest.CaptureFixture[str]
    runs: int = 0

    @property
    def run(self) -> ModuleType:
        if self.loaded is None:
            pytest.fail(self.load_error)
        return self.loaded

    def step(self) -> Any:
        steps = getattr(self.run, "STEPS", {})
        if STEP not in steps:
            pytest.fail("B9: evals/run.py STEPS has no `bot_intent` step (tech-design 16.7)")
        return steps[STEP]

    def main(self, *extra: str, client: Any, steps: Any = None) -> Outcome:
        if steps is None:
            self.step()
        self.runs += 1
        out_dir = self.tmp / f"out{self.runs}"
        argv = [
            "--step",
            STEP,
            "--sets-dir",
            str(self.sets_dir),
            "--out",
            str(out_dir),
            "--db",
            str(out_dir / "evals.db"),
            *extra,
        ]
        self.capsys.readouterr()
        try:
            code = self.run.main(argv, client=client, steps=steps, now=Clock(FIXED_NOW))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
        captured = self.capsys.readouterr()
        reports = sorted(out_dir.glob("*.json")) if out_dir.exists() else []
        report = json.loads(reports[0].read_text(encoding="utf-8")) if len(reports) == 1 else None
        return Outcome(code, captured.out, captured.err, report)

    def db_path(self) -> Path:
        return self.tmp / f"out{self.runs}" / "evals.db"


def _load_runner() -> tuple[ModuleType | None, str]:
    if not RUN_PY.exists():
        return None, "B9: evals/run.py does not exist (tech-design 16.7)"
    name = f"ladle_e1_run_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, RUN_PY)
    if spec is None or spec.loader is None:
        return None, "B9: evals/run.py cannot be loaded by path"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        return None, f"B9: evals/run.py cannot be loaded by path: {exc!r}"
    return module, ""


@pytest.fixture
def e1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[E1]:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "LADLE_TEST_ANTHROPIC_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LADLE_EVALS_DIR", raising=False)
    monkeypatch.chdir(REPO)
    sets_dir = tmp_path / "sets"
    (sets_dir / "intent").mkdir(parents=True)
    shutil.copyfile(FIXTURE, sets_dir / SET_FILE)
    scratch = tmp_path / "scratch_tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    run, load_error = _load_runner()
    try:
        yield E1(run, load_error, tmp_path, sets_dir, scratch, capsys)
    finally:
        if run is not None:
            sys.modules.pop(run.__name__, None)


# ---------------------------------------------------------------------------------------------
# Expected scores, worked out from EXPECTED


def _expected_keyword(run: ModuleType, case_id: str) -> bool:
    if case_id in ERROR_IDS:
        return False
    case = CASES[case_id]
    return bool(run.keyword_action(case["text"]) == case["expected"]["action"])


def _expected_slice(run: ModuleType, metric: str, ids: list[str]) -> tuple[int, int, list[str]]:
    passed = total = 0
    failed = []
    for case_id in ids:
        if metric == "keyword_action_correct":
            result: bool | None = _expected_keyword(run, case_id)
        else:
            result = EXPECTED[case_id][metric]
        if result is None:
            continue
        total += 1
        if result:
            passed += 1
        else:
            failed.append(case_id)
    return passed, total, failed


def _assert_scores(run: ModuleType, report: dict[str, Any], slices: dict[str, list[str]]) -> None:
    run_ids = slices["all"]
    for metric in METRICS:
        assert metric in report["scores"], f"B9: the report has no scores for {metric}"
        for name, ids in slices.items():
            assert name in report["scores"][metric], f"B9: {metric} has no `{name}` slice"
            got = report["scores"][metric][name]
            passed, total, _ = _expected_slice(run, metric, ids)
            assert (got["passed"], got["total"]) == (passed, total), (
                f"B9: {metric}/{name} scored {got['passed']}/{got['total']}, "
                f"the contract gives {passed}/{total}"
            )
            if total == 0:
                assert got["rate"] is None, f"B9: {metric}/{name} rate must be null at total 0"
            else:
                assert got["rate"] == pytest.approx(passed / total)
        _, _, failed = _expected_slice(run, metric, run_ids)
        got_failed = sorted(report["failed_case_ids"].get(metric, []))
        assert got_failed == sorted(failed), (
            f"B9: failed_case_ids for {metric} are {got_failed}, the contract gives "
            f"{sorted(failed)} (a metric that does not apply leaves the case out)"
        )


def _bar_keys() -> list[str]:
    keys: list[str] = []
    inside = False
    for line in BARS.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            inside = line.split(":", 1)[0].strip() == STEP
            continue
        if inside:
            keys.append(line.strip().split(":", 1)[0])
    return keys


# ---------------------------------------------------------------------------------------------
# B9


def test_B9_bot_intent_step_is_registered_per_contract(e1: E1) -> None:
    step = e1.step()
    assert step.purpose == "bot_intent", "B9: the step's purpose must be `bot_intent`"
    assert step.prompt == "bot_intent", "B9: the step must use prompt `bot_intent` (prod's)"
    assert step.set_file == SET_FILE, f"B9: the step's set file must be {SET_FILE}"
    assert set(step.metrics) == set(METRICS), (
        f"B9: the step's metrics are {sorted(step.metrics)}, 16.7 names {sorted(METRICS)}"
    )


def test_B9_tuning_run_scores_each_case_as_prod_reads_the_model(e1: E1) -> None:
    client = FakeClient()
    outcome = e1.main(client=client)
    assert outcome.code == 0, f"B9: the run did not complete (exit {outcome.code}): {outcome.err}"
    report = outcome.report
    assert report is not None, "B9: expected one report file"
    assert report["step"] == STEP and report["purpose"] == "bot_intent"
    assert report["held_out_included"] is False
    assert report["case_ids"] == TUNING_IDS, "B9: case_ids must be the tuning cases in set order"
    assert report["not_run_case_ids"] == []
    assert report["errors"] == dict.fromkeys(ERROR_IDS, "ValueError"), (
        "B9: a label error (expected dish not in `dishes`, a field the action doesn't take, an "
        f"unknown field) is a ValueError case error, and no other case errors; got "
        f"{report['errors']}"
    )
    assert report["stopped"] is None
    _assert_scores(e1.run, report, {"all": TUNING_IDS})


def test_B9_held_out_run_scores_every_slice(e1: E1) -> None:
    outcome = e1.main("--held-out", client=FakeClient())
    assert outcome.code == 0, f"B9: the held-out run did not complete: {outcome.err}"
    report = outcome.report
    assert report is not None, "B9: expected one report file"
    assert report["held_out_included"] is True
    assert report["case_ids"] == ALL_IDS
    _assert_scores(
        e1.run,
        report,
        {"all": ALL_IDS, "tuning": TUNING_IDS, "held_out": HELD_OUT_IDS},
    )


def test_B9_one_prod_shaped_call_per_case_and_held_out_never_sent(e1: E1) -> None:
    client = FakeClient()
    outcome = e1.main(client=client)
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    sent = client.messages.sent()
    leaked = sorted(set(sent) & set(HELD_OUT_IDS))
    assert not leaked, f"B9: held-out cases reached the model without --held-out: {leaked}"
    for case_id in TUNING_IDS:
        n = len(sent.get(case_id, []))
        if case_id in ERROR_IDS:
            assert n <= 1, f"B9: case {case_id} made {n} model calls"
        else:
            assert n == 1, f"B9: case {case_id} made {n} model calls, prod makes exactly one"
    prompt_text = PROMPT.read_text(encoding="utf-8")
    for request in client.messages.created:
        tools = request.get("tools") or []
        names = [t.get("name") if isinstance(t, dict) else getattr(t, "name", None) for t in tools]
        assert names == ["choose_action"], f"B9: the call must offer only choose_action: {names}"
        strict = tools[0].get("strict") if isinstance(tools[0], dict) else tools[0].strict
        assert strict is True, "B9: choose_action must be strict, as in prod (8.2)"
        choice = request.get("tool_choice")
        kind = choice.get("type") if isinstance(choice, dict) else getattr(choice, "type", None)
        assert kind == "auto", f"B9: tool_choice must be auto, as in prod; got {choice!r}"
        assert _system_text(request).strip() == prompt_text.strip(), (
            "B9: the system prompt must be app/prompts/bot_intent.md, the prompt prod uses"
        )
        assert len(request["messages"]) == 1, "B9: one user message per case, as in prod"
        assert request.get("max_tokens") == BOT_INTENT_MAX_TOKENS, (
            f"B9: the call must use bot_intent's max_tokens of {BOT_INTENT_MAX_TOKENS:,} "
            f"(tech-design 7.1, his card 12 Dec); got {request.get('max_tokens')!r}"
        )

    report = outcome.report
    assert report is not None
    assert report["prompt"]["name"] == "bot_intent"
    with sqlite3.connect(e1.db_path()) as conn:
        rows = conn.execute("SELECT purpose, prompt_name, cost_usd FROM llm_calls").fetchall()
    assert len(rows) == len(client.messages.created), "B9: one llm_calls row per model call"
    assert {(r[0], r[1]) for r in rows} == {("bot_intent", "bot_intent")}
    assert report["cost_usd"] == pytest.approx(sum(r[2] for r in rows))


def test_B9_context_is_built_from_each_case_alone(e1: E1) -> None:
    client = FakeClient()
    outcome = e1.main(client=client)
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    sent = {cid: _user_text(reqs[0]) for cid, reqs in client.messages.sent().items()}
    for case_id in TUNING_IDS:
        if case_id in ERROR_IDS:
            continue
        assert case_id in sent, f"B9: case {case_id} never reached the model"
        user = sent[case_id]
        assert "<today>" in user and "2026-12-16" in user, (
            f"B9: case {case_id}'s turn has no <today> block with the case's date (8.2 context)"
        )
        assert "<message>" in user, f"B9: case {case_id}'s turn has no <message> block"
        assert "<dishes>" in user and TAMIL_MARKER in user, (
            f"B9: case {case_id}'s turn does not list the case's dishes with Tamil names"
        )
        has_note = NOTE_TEXT_MARKER in user
        assert has_note == (case_id == "t08"), (
            f"B9: case {case_id}: an open note must reach the model only in the case that seeds "
            "it (a scratch database per case)"
        )
    t10 = sent["t10"]
    plan_block = t10[t10.find("<plan>") :] if "<plan>" in t10 else ""
    assert "Pumpkin kootu" in plan_block and "2026-12-15" in plan_block, (
        "B9: case t10's plan (15 Dec lunch) is not in its <plan> block"
    )
    t09 = sent["t09"]
    assert "<bills>" in t09 and "3" in t09[t09.find("<bills>") :], (
        "B9: case t09's bill is not in its <bills> block (8.9)"
    )


def test_B9_message_is_cut_to_the_poller_limit_before_the_call(e1: E1) -> None:
    client = FakeClient()
    outcome = e1.main(client=client)
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    sent = client.messages.sent()
    assert CUT_ID in sent, f"B9: case {CUT_ID} never reached the model"
    user = _user_text(sent[CUT_ID][0])
    text = CASES[CUT_ID]["text"]
    assert len(text) > MAX_TEXT_CHARS
    assert PAST_CUT_MARKER not in user, (
        "B9: text past the poller's 1,000 characters reached the model; prod cuts it (8.1, 16.7)"
    )
    message = user[user.find("<message>") :] if "<message>" in user else ""
    assert text[:MAX_TEXT_CHARS] in message, (
        "B9: the first 1,000 characters of the message are not in the <message> block"
    )


def test_B9_scratch_databases_are_removed_and_eval_db_holds_no_case_data(e1: E1) -> None:
    outcome = e1.main(client=FakeClient())
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    left = sorted(p.name for p in e1.scratch.rglob("*"))
    assert left == [], f"B9: scratch files were left after the run: {left}"
    with sqlite3.connect(e1.db_path()) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("dishes", "meals", "plans", "notes", "purchases", "purchase_lines"):
            if table in tables:
                n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
                assert n == 0, f"B9: case data was seeded into the eval database ({table})"


def test_B9_report_and_output_carry_no_case_or_model_text(e1: E1) -> None:
    outcome = e1.main("--held-out", client=FakeClient())
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    assert outcome.report is not None
    dumped = json.dumps(outcome.report, ensure_ascii=False)
    for where, text in (("report", dumped), ("stdout", outcome.out), ("stderr", outcome.err)):
        for marker in REPORT_MARKERS:
            assert marker not in text, f"B9: the {where} carries case, note or model text"
        for case in CASES.values():
            for name in ("Lemon rice", "Pumpkin kootu", "beans"):
                if name in case["text"]:
                    assert name not in text, f"B9: the {where} carries case text"


def test_B9_keyword_baseline_needs_no_model(e1: E1) -> None:
    from app.bot.actions import ACTIONS

    e1.step()
    assert hasattr(e1.run, "keyword_action"), "B9: evals/run.py has no keyword_action (16.7)"
    for case in CASES.values():
        got = e1.run.keyword_action(case["text"])
        assert isinstance(got, str) and got in ACTIONS, (
            f"B9: keyword_action gave {got!r} for case {case['id']}, not an 8.2 action"
        )
        assert got != "out_of_scope", "B9: the keyword router never answers out_of_scope (16.7)"

    first = e1.main(client=FakeClient())
    every_reply_out_of_scope = {cid: ([tool_use(raw("out_of_scope"))], "tool_use") for cid in CASES}
    second = e1.main(client=FakeClient(every_reply_out_of_scope))
    assert first.report is not None and second.report is not None
    metric = "keyword_action_correct"
    assert first.report["scores"][metric] == second.report["scores"][metric], (
        "B9: the keyword baseline changed with the model's answers; it must not use the model"
    )
    assert first.report["scores"]["action_correct"] != second.report["scores"]["action_correct"]


def test_B9_every_locked_bar_has_a_score_to_compare(e1: E1) -> None:
    keys = _bar_keys()
    assert keys, "B9: evals/bars.yaml has no bot_intent block"
    unknown = [k for k in keys if k not in BAR_SCORES and k not in NOT_A_SCORE]
    assert not unknown, f"B9: bars.yaml bot_intent keys with no score mapped in 16.7: {unknown}"
    outcome = e1.main("--held-out", client=FakeClient())
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    report = outcome.report
    assert report is not None
    for key in keys:
        if key in NOT_A_SCORE:
            continue
        for metric, name in BAR_SCORES[key]:
            assert name in report["scores"].get(metric, {}), (
                f"B9: bar `{key}` needs the score {metric}/{name}, which the report lacks"
            )
    assert "fields_exact" not in report["scores"], (
        "B9: fields_exact is scored as four metrics, one per field the bar names (16.7)"
    )


def test_B9_check_counts_the_set_without_a_model(e1: E1) -> None:
    client = FakeClient()
    e1.step()
    e1.capsys.readouterr()
    argv = ["--step", STEP, "--sets-dir", str(e1.sets_dir), "--check"]
    try:
        code = e1.run.main(argv, client=client, steps=None, now=Clock(FIXED_NOW))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
    out = e1.capsys.readouterr().out
    assert code == 0, f"B9: --check on a valid set exited {code}"
    assert f"cases {len(ALL_IDS)}, held out {len(HELD_OUT_IDS)}" in out
    assert not client.touched, "B9: --check used the model client"


# ---------------------------------------------------------------------------------------------
# B9: case codes (tech-design 16.7 "Case codes (E1 tuning, 12 Dec)")

CODE_RE = re.compile(r"^[a-z0-9_+]{1,60}$")
CODE_TEXT_MARKER = "E1CODETEXT"
BAD_NAME = "Bad Name E1CODENAME"


class E1ToyCaseFailure(Exception):
    """A toy step's own case error; its message carries a marker the report must not hold."""


# Codes the toy step returns for every case it runs, and what the report must hold for them.
TOY_CODES = {
    "kept": "fine_code",
    "joined": "date+slot",
    "digits": "abc123",
    "spaced": "has space",
    "upper": "SHOW_PLAN",
    "long": "x" * 61,
    "empty": "",
    "text": f"{CODE_TEXT_MARKER} free text",
    BAD_NAME: "fine",
}
TOY_EXPECTED = {
    "kept": "fine_code",
    "joined": "date+slot",
    "digits": "abc123",
    "spaced": "other",
    "upper": "other",
    "long": "other",
    "empty": "other",
    "text": "other",
}
TOY_ERROR_ID = "t03"


def _toy_step(e1: E1, *, codes: bool = True, call_model: bool = False) -> Any:
    def run_case(call: Any, case: Any) -> Any:
        if case.id == TOY_ERROR_ID:
            raise E1ToyCaseFailure(f"{CODE_TEXT_MARKER} {case.data['text']}")
        if call_model:
            call([{"role": "user", "content": case.data["text"]}])
        return case.id

    def score_case(case: Any, output: Any) -> dict[str, bool]:
        return {"ran": output == case.id}

    kwargs: dict[str, Any] = {
        "name": STEP,
        "purpose": "bot_intent",
        "prompt": "bot_intent",
        "set_file": SET_FILE,
        "metrics": ("ran",),
        "run_case": run_case,
        "score_case": score_case,
    }
    if codes:
        kwargs["case_codes"] = lambda case, output: dict(TOY_CODES)
    try:
        return e1.run.Step(**kwargs)
    except TypeError as exc:
        pytest.fail(f"B9: Step has no `case_codes` field (16.7 case codes): {exc}")


def _assert_codes_shape(report: dict[str, Any], ids: list[str]) -> dict[str, dict[str, str]]:
    assert "case_codes" in report, "B9: a step with case_codes gives the report `case_codes`"
    codes = report["case_codes"]
    assert isinstance(codes, dict)
    assert list(codes) == ids, (
        f"B9: case_codes must hold every case run, in set order: {list(codes)} vs {ids}"
    )
    for case_id, per_case in codes.items():
        assert isinstance(per_case, dict) and per_case, f"B9: no codes for case {case_id}"
        for name, code in per_case.items():
            assert isinstance(name, str) and CODE_RE.match(name), (
                f"B9: case {case_id} has a code name outside ^[a-z0-9_+]{{1,60}}$"
            )
            assert isinstance(code, str) and CODE_RE.match(code), (
                f"B9: case {case_id} code {name} is outside ^[a-z0-9_+]{{1,60}}$"
            )
    return dict(codes)


def test_B9_case_codes_are_written_only_for_a_step_that_sets_them(e1: E1) -> None:
    with_codes = e1.main(client=FakeClient(), steps={STEP: _toy_step(e1)})
    assert with_codes.code == 0, f"B9: the toy run did not complete: {with_codes.err}"
    assert with_codes.report is not None
    _assert_codes_shape(with_codes.report, TUNING_IDS)

    without = e1.main(client=FakeClient(), steps={STEP: _toy_step(e1, codes=False)})
    assert without.code == 0, f"B9: the toy run did not complete: {without.err}"
    assert without.report is not None
    assert "case_codes" not in without.report, (
        "B9: a step without case_codes leaves the report as before (no `case_codes` field)"
    )


def test_B9_case_codes_keep_only_safe_codes_and_name_case_errors(e1: E1) -> None:
    outcome = e1.main("--held-out", client=FakeClient(), steps={STEP: _toy_step(e1)})
    assert outcome.code == 0, f"B9: the toy run did not complete: {outcome.err}"
    report = outcome.report
    assert report is not None
    codes = _assert_codes_shape(report, ALL_IDS)
    assert codes[TOY_ERROR_ID] == {"error": "e1toycasefailure"}, (
        "B9: a case error's codes are {'error': <exception class name, lower-cased>}; got "
        f"{codes[TOY_ERROR_ID]}"
    )
    for case_id in ALL_IDS:
        if case_id == TOY_ERROR_ID:
            continue
        got = codes[case_id]
        for name, want in TOY_EXPECTED.items():
            assert got.get(name) == want, (
                f"B9: case {case_id} code {name!r} is {got.get(name)!r}, 16.7 gives {want!r} "
                "(a code outside the pattern becomes `other`)"
            )
        assert BAD_NAME not in got, "B9: a code name outside the pattern reached the report"
    dumped = json.dumps(report, ensure_ascii=False)
    for marker in (CODE_TEXT_MARKER, "E1CODENAME", CASE_TEXT_MARKER):
        assert marker not in dumped, "B9: free text reached the report through case codes"
    for where, text in (("stdout", outcome.out), ("stderr", outcome.err)):
        assert CODE_TEXT_MARKER not in text, f"B9: free text from case codes reached {where}"


def test_B9_case_codes_leave_out_cases_not_run(e1: E1) -> None:
    # bot_intent's estimate per call is 900 * $2/MTok + 2,000 * $10/MTok = $0.0218 (max_tokens
    # 2,000, tech-design 7.1, 12 Dec) and a call costs $0.003 (120 tokens out), so under $0.022
    # the first call fits and the second ($0.003 + $0.0218) does not.
    step = _toy_step(e1, call_model=True)
    outcome = e1.main("--cap", "0.022", client=FakeClient(), steps={STEP: step})
    assert outcome.code == 3, f"B9: the capped toy run should stop with exit 3: {outcome.err}"
    report = outcome.report
    assert report is not None
    assert report["case_ids"] == ["t01"], (
        "B9: only t01 fits under the cap when each call reserves bot_intent's max_tokens of "
        "2,000 (7.1)"
    )
    _assert_codes_shape(report, ["t01"])


# bot_intent codes per case for MODEL_REPLIES: chose, rejected, wrong_fields (keyword apart).
NONE = "none"
CODES: dict[str, tuple[str | set[str], str, str]] = {
    "t01": ("show_plan", NONE, "to_date"),
    "h01": ("show_spend", NONE, NONE),
    "t02": ("swap_meal", NONE, NONE),  # casing differs from the label, values equal
    "t03": ("swap_meal", NONE, "dish"),  # dish missing
    "t04": ("out_of_scope", NONE, NONE),
    "t05": ("skip_day", NONE, NONE),  # wrong action; the label has no fields
    "h02": ("swap_meal", NONE, NONE),  # wrong action, same date and slot
    "t06": (NONE, "no_tool_call", NONE),
    "t07": ("skip_day", "date_window", "date"),
    "t08": ("cancel_note", NONE, NONE),
    "t09": ("bill_save_anyway", NONE, NONE),
    "h03": ("help", NONE, NONE),
    "t10": ("set_meal_status", NONE, NONE),
    "t11": ("add_note", NONE, NONE),  # the extra date is not a label field
    "t12": ("show_notes", NONE, NONE),  # only the first block counts
    "t13": ({NONE, "show_shopping_list"}, "refusal", NONE),
    "t17": ("help", NONE, NONE),
}

# bad_field (16.7, 12 Dec): Rejected.field when validate refused the first choice, else none.
# Only t07 is refused by validate in MODEL_REPLIES (t06 and t13 are refused reading the reply).
BAD_FIELD: dict[str, str] = {"t07": "date"}

VARIANT_REPLIES = dict(MODEL_REPLIES)
VARIANT_REPLIES.update(
    {
        # An action name in other casing: validate lower-cases it; chose is the 8.2 name.
        "t01": (
            [tool_use(raw("Show_Plan", from_date="2026-12-16", to_date="2026-12-18"))],
            "tool_use",
        ),
        # Three scored fields wrong (all valid in the window): joined by + in sorted order.
        "t02": (
            [tool_use(raw("swap_meal", date="2026-12-18", slot="lunch", dish="Tomato rice"))],
            "tool_use",
        ),
        # An action name not in 8.2.
        "t04": ([tool_use(raw("book_taxi"))], "tool_use"),
    }
)
VARIANT_CODES = dict(CODES)
VARIANT_CODES.update(
    {
        "t01": ("show_plan", NONE, "to_date"),
        "t02": ("swap_meal", NONE, "date+dish+slot"),
        "t04": ("invalid", "unknown_action", NONE),
    }
)


# Each kind of validate refusal, one per tuning case (8.2 Validation, `Rejected.field`): the
# label stays as in the fixture, so wrong_fields is worked out against it as above.
BAD_FIELD_REPLIES = dict(MODEL_REPLIES)
BAD_FIELD_REPLIES.update(
    {
        # unknown_ref on dish: the name is no active dish; as a field it differs from the label.
        "t03": (
            [tool_use(raw("swap_meal", date="2026-12-18", slot="lunch", dish="Sunleaf kurma"))],
            "tool_use",
        ),
        # bad_fields: a set field skip_day doesn't take (the label, out_of_scope, has no fields).
        "t05": ([tool_use(raw("skip_day", date="2026-12-19", slot="lunch"))], "tool_use"),
        # unknown_ref on note_id: no such open note (note_id is not a scored label field).
        "t08": ([tool_use(raw("cancel_note", note_id=4242))], "tool_use"),
        # bad_fields: a status outside the enum (status is not a scored label field).
        "t10": (
            [
                tool_use(
                    raw(
                        "set_meal_status",
                        date="2026-12-15",
                        slot="lunch",
                        status="eaten",
                        actual_dish="Tomato rice",
                    )
                )
            ],
            "tool_use",
        ),
        # bad_fields: the key set itself is wrong (an extra key) -> `keys`.
        "t11": (
            [tool_use({**raw("add_note", note_type="exclude_item", item="beans"), "force": True})],
            "tool_use",
        ),
    }
)
BAD_FIELD_CODES = dict(CODES)
BAD_FIELD_CODES.update(
    {
        "t03": ("swap_meal", "unknown_ref", "dish"),
        "t05": ("skip_day", "bad_fields", NONE),
        "t08": ("cancel_note", "unknown_ref", NONE),
        "t10": ("set_meal_status", "bad_fields", NONE),
        "t11": ("add_note", "bad_fields", NONE),
    }
)
BAD_FIELD_VARIANT = {**BAD_FIELD, "t03": "dish", "t05": "slot", "t08": "note_id"}
BAD_FIELD_VARIANT.update({"t10": "status", "t11": "keys"})


def _assert_bot_intent_codes(
    e1: E1,
    report: dict[str, Any],
    ids: list[str],
    table: dict[str, tuple[str | set[str], str, str]],
    bad_field: dict[str, str] = BAD_FIELD,
) -> None:
    codes = _assert_codes_shape(report, ids)
    for case_id in ids:
        got = codes[case_id]
        if case_id in ERROR_IDS:
            assert got == {"error": "valueerror"}, (
                f"B9: label-error case {case_id} must have codes {{'error': 'valueerror'}}, "
                f"got {got}"
            )
            continue
        assert set(got) == {"chose", "rejected", "wrong_fields", "keyword", "bad_field"}, (
            f"B9: bot_intent codes are chose, rejected, wrong_fields, keyword and bad_field; "
            f"case {case_id} has {sorted(got)}"
        )
        want_field = bad_field.get(case_id, NONE)
        assert got["bad_field"] == want_field, (
            f"B9: case {case_id} bad_field={got['bad_field']!r}, 16.7 gives {want_field!r} "
            "(Rejected.field when validate refused the first choice, else none)"
        )
        chose, rejected, wrong = table[case_id]
        allowed = chose if isinstance(chose, set) else {chose}
        assert got["chose"] in allowed, (
            f"B9: case {case_id} chose={got['chose']!r}, 16.7 gives {sorted(allowed)}"
        )
        assert got["rejected"] == rejected, (
            f"B9: case {case_id} rejected={got['rejected']!r}, 16.7 gives {rejected!r}"
        )
        assert got["wrong_fields"] == wrong, (
            f"B9: case {case_id} wrong_fields={got['wrong_fields']!r}, 16.7 gives {wrong!r}"
        )
        text = CASES[case_id]["text"]
        keyword = {e1.run.keyword_action(text), e1.run.keyword_action(text[:MAX_TEXT_CHARS])}
        assert got["keyword"] in keyword, (
            f"B9: case {case_id} keyword={got['keyword']!r}, keyword_action gives {keyword}"
        )


def test_B9_bot_intent_case_codes_say_why_each_case_scored_as_it_did(e1: E1) -> None:
    outcome = e1.main(client=FakeClient())
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    assert outcome.report is not None
    _assert_bot_intent_codes(e1, outcome.report, TUNING_IDS, CODES)

    held = e1.main("--held-out", client=FakeClient())
    assert held.code == 0, f"B9: the held-out run did not complete: {held.err}"
    assert held.report is not None
    _assert_bot_intent_codes(e1, held.report, ALL_IDS, CODES)


def test_B9_bot_intent_case_codes_name_invalid_actions_and_join_wrong_fields(e1: E1) -> None:
    outcome = e1.main(client=FakeClient(VARIANT_REPLIES))
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    assert outcome.report is not None
    _assert_bot_intent_codes(e1, outcome.report, TUNING_IDS, VARIANT_CODES)
    dumped = json.dumps(outcome.report, ensure_ascii=False)
    assert "book_taxi" not in dumped, "B9: an action name the model made up reached the report"


def test_B9_bot_intent_case_codes_name_the_field_validate_refused(e1: E1) -> None:
    """16.7 bad_field: Rejected.field (8.2) for bad_fields and unknown_ref, `keys` for a wrong
    key set; none for every case validate did not refuse (an unknown action included)."""
    outcome = e1.main(client=FakeClient(BAD_FIELD_REPLIES))
    assert outcome.code == 0, f"B9: the run did not complete: {outcome.err}"
    assert outcome.report is not None
    _assert_bot_intent_codes(
        e1, outcome.report, TUNING_IDS, BAD_FIELD_CODES, bad_field=BAD_FIELD_VARIANT
    )
    dumped = json.dumps(outcome.report, ensure_ascii=False)
    assert "Sunleaf" not in dumped and "eaten" not in dumped, (
        "B9: a value the model gave reached the report through bad_field"
    )
