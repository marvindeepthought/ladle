"""Unit tests for the E1 `bot_intent` eval step in evals/run.py (tech-design 16.7).

Synthetic cases and a fake SDK client only; no model, no network.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as NS
from typing import Any

import pytest

from app.bot.actions import FIELD_TYPES

REPO = Path(__file__).resolve().parents[1]
TODAY = "2026-12-14"  # a Monday


@pytest.fixture
def run() -> Iterator[ModuleType]:
    name = f"ladle_eval_run_e1_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, REPO / "evals" / "run.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)


def _tool_input(action: str, **fields: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {"action": action}
    for key, kind in FIELD_TYPES.items():
        raw[key] = fields.get(key, "" if kind == "string" else 0)
    return raw


class _Client:
    """Answers each request by the text inside <message>, as a `choose_action` tool call.
    An answer of None is a reply with no tool call; the request log keeps every user turn."""

    def __init__(self, answers: Mapping[str, dict[str, Any] | None]) -> None:
        self.answers = answers
        self.turns: list[str] = []
        self.requests: list[dict[str, Any]] = []

        def create(**request: Any) -> NS:
            self.requests.append(request)
            turn = request["messages"][0]["content"]
            self.turns.append(turn)
            text = turn.split("<message>\n", 1)[1].split("\n</message>", 1)[0]
            answer = self.answers[text]
            content = (
                [NS(type="text", text="?")]
                if answer is None
                else [NS(type="tool_use", id="t1", name="choose_action", input=answer)]
            )
            return NS(
                stop_reason="end_turn" if answer is None else "tool_use",
                usage=NS(input_tokens=800, output_tokens=60),
                content=content,
            )

        self.messages = NS(count_tokens=lambda **r: NS(input_tokens=800), create=create)


DISHES = [
    {"name_en": "Vatha kuzhambu", "name_ta": "vatha kuzhambu"},
    {"name_en": "Rasam", "name_ta": "rasam"},
    "Idli",
]


def _case(case_id: str, text: str, expected: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "id": case_id,
        "held_out": extra.pop("held_out", False),
        "text": text,
        "today": TODAY,
        "dishes": DISHES,
        "expected": expected,
        **extra,
    }


def _write_set(sets: Path, cases: list[dict[str, Any]]) -> None:
    (sets / "intent").mkdir(parents=True)
    lines = [json.dumps(c) for c in cases] + [json.dumps({"complete": True})]
    (sets / "intent" / "phrasings.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _report(run: ModuleType, tmp_path: Path, cases: list, client: _Client, *extra: str) -> dict:
    sets, out = tmp_path / "sets", tmp_path / "out"
    _write_set(sets, cases)
    code = run.main(
        ["--step", "bot_intent", "--sets-dir", str(sets), "--out", str(out), *extra],
        client=client,
    )
    assert code == 0
    (path,) = out.glob("eval-*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_step_is_registered_with_the_bot_intent_prompt(run: ModuleType) -> None:
    step = run.STEPS["bot_intent"]
    assert (step.purpose, step.prompt, step.set_file) == (
        "bot_intent",
        "bot_intent",
        "intent/phrasings.jsonl",
    )
    assert step.metrics == run.INTENT_METRICS


def test_scores_each_metric_only_where_it_applies(run: ModuleType, tmp_path: Path) -> None:
    cases = [
        _case("c1", "whats for dinner", {"action": "show_plan", "from_date": TODAY,
                                          "to_date": TODAY}),
        _case("c2", "vatha kolambu tmrw lunch", {"action": "swap_meal", "date": "2026-12-15",
                                                 "slot": "lunch", "dish": "Vatha kuzhambu"}),
        _case("c3", "why did she add so much salt", {"action": "out_of_scope"}),
        _case("c4", "skip wed", {"action": "skip_day", "date": "2026-12-16"}),
        _case("c5", "hmm", {"action": "unclear", "question": "anything"}),
    ]  # fmt: skip
    client = _Client(
        {
            "whats for dinner": _tool_input("show_plan", from_date=TODAY, to_date=TODAY),
            # right action and slot, wrong dish: fails fields and the dish slice
            "vatha kolambu tmrw lunch": _tool_input(
                "swap_meal", date="2026-12-15", slot="lunch", dish="Rasam"
            ),
            # a write for an out-of-scope line
            "why did she add so much salt": _tool_input("skip_day", date="2026-12-16"),
            "skip wed": _tool_input("skip_day", date="2026-12-16", reason="guests"),
            "hmm": None,  # no tool call: rejected, counts as unclear
        }
    )
    report = _report(run, tmp_path, cases, client)
    s = {m: (v["all"]["passed"], v["all"]["total"]) for m, v in report["scores"].items()}
    assert s["action_correct"] == (4, 5)
    assert s["no_write_when_should_not"] == (2, 3)  # c1, c3, c5; c3 wrote
    assert s["out_of_scope_says_cant"] == (0, 1)
    assert s["field_date"] == (3, 3)  # c1, c2, c4; free-text reason not compared
    assert s["field_slot"] == (1, 1)
    assert s["field_dish"] == (0, 1)
    assert s["field_note_type"] == (0, 0)
    assert s["dish_name_slice"] == (1, 1)  # action recall on dish lines (16.2)
    assert report["failed_case_ids"]["field_dish"] == ["c2"]
    assert report["failed_case_ids"]["out_of_scope_says_cant"] == ["c3"]
    assert report["errors"] == {}
    assert s["keyword_action_correct"][1] == 5


def test_context_is_seeded_and_held_out_lines_stay_back(run: ModuleType, tmp_path: Path) -> None:
    cases = [
        _case(
            "c1",
            "cancel the no rasam note",
            {"action": "cancel_note", "note_id": 7},
            plan=[{"date": "2026-12-15", "slot": "lunch", "dishes": ["Rasam"]}],
            notes=[{"id": 7, "type": "exclude_dish", "text": "no rasam this week"}],
            bills=[
                {"id": 12, "date": "2026-12-13", "total": 640.5, "lines": 3, "state": "invalid"}
            ],
        ),  # fmt: skip
        _case("c2", "secret held line", {"action": "help"}, held_out=True),
    ]
    client = _Client({"cancel the no rasam note": _tool_input("cancel_note", note_id=7)})
    report = _report(run, tmp_path, cases, client)
    assert report["case_ids"] == ["c1"]
    assert report["scores"]["action_correct"]["all"] == {"passed": 1, "total": 1, "rate": 1.0}
    # note ids are checked by validate, not scored
    assert report["scores"]["field_date"]["all"]["total"] == 0
    (turn,) = client.turns
    assert "2026-12-15 Tue lunch: Rasam (planned)" in turn
    assert "7 | exclude_dish | no rasam this week" in turn
    assert "12 | 2026-12-13 | 640.50 | 3 lines | needs a look" in turn
    assert "secret held line" not in turn
    (request,) = client.requests
    assert [t["name"] for t in request["tools"]] == ["choose_action"]
    assert request["tool_choice"] == {"type": "auto"}


def test_held_out_run_scores_each_slice(run: ModuleType, tmp_path: Path) -> None:
    cases = [
        _case("c1", "hi", {"action": "help"}),
        _case("c2", "hello there", {"action": "help"}, held_out=True),
    ]
    client = _Client({"hi": _tool_input("help"), "hello there": _tool_input("show_notes")})
    report = _report(run, tmp_path, cases, client, "--held-out")
    action = report["scores"]["action_correct"]
    assert (action["tuning"]["passed"], action["held_out"]["passed"]) == (1, 0)
    # no field labels at all: the metric is empty, rate null, nobody failed it
    assert report["scores"]["field_date"]["all"] == {"passed": 0, "total": 0, "rate": None}
    assert report["failed_case_ids"]["field_date"] == []


def test_a_label_naming_an_unknown_dish_is_a_case_error(run: ModuleType, tmp_path: Path) -> None:
    cases = [_case("c1", "make it pongal", {"action": "swap_meal", "date": TODAY,
                                            "slot": "dinner", "dish": "Pongal"})]  # fmt: skip
    report = _report(run, tmp_path, cases, _Client({}))
    assert report["errors"] == {"c1": "ValueError"}
    assert report["case_ids"] == ["c1"]


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("whats for dinner tomorrow", "show_plan"),
        ("skip friday", "skip_day"),
        ("no dinner tomorrow", "skip_meal"),
        ("make it rasam", "swap_meal"),
        ("ran out of onions", "add_note"),
        ("hello", "help"),
        ("asdf", "unclear"),
    ],
)
def test_keyword_router_baseline(run: ModuleType, text: str, action: str) -> None:
    assert run.keyword_action(text) == action


def test_a_label_field_its_action_does_not_take_is_a_case_error(
    run: ModuleType, tmp_path: Path
) -> None:
    cases = [_case("c1", "show notes", {"action": "show_notes", "slot": "lunch"})]
    report = _report(run, tmp_path, cases, _Client({"show notes": _tool_input("show_notes")}))
    assert report["errors"] == {"c1": "ValueError"}


def test_message_is_cut_like_the_poller(run: ModuleType, tmp_path: Path) -> None:
    text = "hi " + "x" * 1200 + " TAILMARK"
    client = _Client({text[:1000]: _tool_input("help")})
    report = _report(run, tmp_path, [_case("c1", text, {"action": "help"})], client)
    assert report["scores"]["action_correct"]["all"]["passed"] == 1
    assert "TAILMARK" not in client.turns[0]


def test_failed_cases_get_code_only_diagnostics(run: ModuleType, tmp_path: Path) -> None:
    cases = [
        _case("ok", "whats for dinner", {"action": "show_plan", "from_date": TODAY,
                                          "to_date": TODAY}),
        _case("rej", "how much did we spend", {"action": "show_spend", "month": "2026-12"}),
        _case("dish", "vatha kolambu tmrw lunch", {"action": "swap_meal", "date": "2026-12-15",
                                                   "slot": "lunch", "dish": "Vatha kuzhambu"}),
        _case("none", "hmm what", {"action": "show_notes"}),
    ]  # fmt: skip
    client = _Client(
        {
            "whats for dinner": _tool_input("show_plan", from_date=TODAY, to_date=TODAY),
            "how much did we spend": _tool_input("show_spend", month="2026-12"),  # no group_by
            "vatha kolambu tmrw lunch": _tool_input(
                "swap_meal", date="2026-12-15", slot="lunch", dish="Rasam"
            ),
            "hmm what": None,
        }
    )
    report = _report(run, tmp_path, cases, client)
    assert report["diagnostics"] == {
        "rej": {
            "expected": "show_spend",
            "chosen": "unclear",
            "named": "show_spend",
            "rejected": "bad_fields",
            "fields_differ": "month",
        },
        "dish": {
            "expected": "swap_meal",
            "chosen": "swap_meal",
            "named": "swap_meal",
            "rejected": None,
            "fields_differ": "dish",
        },
        "none": {
            "expected": "show_notes",
            "chosen": "unclear",
            "named": None,
            "rejected": "no_tool_call",
            "fields_differ": None,
        },
    }
    assert "spend" not in json.dumps(report["diagnostics"]).replace("show_spend", "")


def test_diagnostic_values_that_are_not_codes_are_left_out(run: ModuleType) -> None:
    got = run._diagnostic(
        {"chosen": "skip_day", "text": "Skip Friday!", "x y": "a", "n": None, "long": "a" * 201}
    )
    assert got == {"chosen": "skip_day", "n": None}
