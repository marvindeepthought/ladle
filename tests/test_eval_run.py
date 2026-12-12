"""Unit tests for evals/run.py helpers (E0). Acceptance tests are in acceptance/."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def run() -> Iterator[ModuleType]:
    name = f"ladle_eval_run_unit_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, REPO / "evals" / "run.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(name, None)


def test_real_caps_file_reads_every_per_run_value(run: ModuleType) -> None:
    caps = run.read_run_caps(REPO / "evals" / "caps.yaml")
    assert caps["bot_intent"] == 0.50
    assert caps["bill_extraction"] == 1.00
    assert caps["capture_bakeoff_total"] == 8.00
    assert "per_issue_eval_usd" not in caps
    assert len(caps) == 10


def test_real_bars_file_top_level_keys(run: ModuleType) -> None:
    keys = run.read_bar_steps(REPO / "evals" / "bars.yaml")
    assert {"bot_intent", "bill_extraction", "note_parse", "week_plan"} <= keys
    assert "set" not in keys and "line_f1" not in keys


def test_registry_holds_only_registered_steps(run: ModuleType) -> None:
    # E0 shipped it empty; I2 added item_normalization (16.7), P6 note_parse (6.4),
    # P2 week_plan (6.5), P4 daily_check (6.6), B5 swap_by_preference (8.6), E1 bot_intent,
    # E2 bill_extraction.
    assert set(run.STEPS) == {
        "bot_intent",
        "bill_extraction",
        "item_normalization",
        "note_parse",
        "week_plan",
        "daily_check",
        "swap_by_preference",
    }
    step = run.STEPS["week_plan"]
    assert (step.purpose, step.prompt, step.set_file) == (
        "week_plan",
        "week_plan",
        "week_plan/weeks.jsonl",
    )
    step = run.STEPS["item_normalization"]
    assert (step.purpose, step.prompt, step.set_file) == (
        "normalization",
        "normalize_items",
        "normalization/names.jsonl",
    )
    step = run.STEPS["note_parse"]
    assert (step.purpose, step.prompt, step.set_file) == (
        "note_parse",
        "parse_note",
        "notes/notes.jsonl",
    )


@pytest.mark.parametrize(
    "text",
    [
        "per_run_usd:\n  a: lots\n",
        "per_run_usd:\n  a: 0\n",
        "per_run_usd:\n  a: nan\n",
        "per_run_usd: 3\n",
        "other:\n  a: 1\n",
        "per_run_usd:\n  - a\n",
    ],
)
def test_bad_caps_file_is_refused(run: ModuleType, tmp_path: Path, text: str) -> None:
    path = tmp_path / "caps.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(run.Refused):
        run.read_run_caps(path)


def test_caps_block_ends_at_next_top_level_key(run: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "caps.yaml"
    path.write_text(
        "# c\nper_run_usd:\n  a: 0.5  # note\n\n  b: 1\nlater:\n  c: 2\n", encoding="utf-8"
    )
    assert run.read_run_caps(path) == {"a": 0.5, "b": 1.0}


def test_blank_lines_in_set_are_ignored(run: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        '\n{"id": "a", "held_out": false, "x": 1}\n\n{"complete": true}\n\n', encoding="utf-8"
    )
    loaded = run.load_set(path)
    assert [(c.id, c.held_out, dict(c.data)) for c in loaded.cases] == [("a", False, {"x": 1})]


_TWO = '{"id": "a", "held_out": false}\n{"id": "b", "held_out": true}\n'


@pytest.mark.parametrize(
    "marker",
    [
        '{"complete": true}',
        '{"complete": true, "n": 2, "held_out": 1}',
        '{"complete": true, "n": 2}',
    ],
)
def test_marker_may_carry_matching_counts(run: ModuleType, tmp_path: Path, marker: str) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(_TWO + marker + "\n", encoding="utf-8")
    assert [c.id for c in run.load_set(path).cases] == ["a", "b"]


@pytest.mark.parametrize(
    ("marker", "reason"),
    [
        ('{"complete": true, "n": 3}', "marker n does not match"),
        ('{"complete": true, "n": 2, "held_out": 0}', "marker held_out does not match"),
        ('{"complete": true, "note": "x"}', 'no {"complete": true} marker'),
        ('{"complete": true, "n": "2"}', 'no {"complete": true} marker'),
        ('{"complete": true, "n": true}', 'no {"complete": true} marker'),
        ('{"complete": false, "n": 2}', 'no {"complete": true} marker'),
    ],
)
def test_marker_with_wrong_or_unknown_counts_is_refused(
    run: ModuleType, tmp_path: Path, marker: str, reason: str
) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(_TWO + marker + "\n", encoding="utf-8")
    with pytest.raises(run.Refused, match=reason) as caught:
        run.load_set(path)
    assert "line 3" in str(caught.value) or "(3)" in str(caught.value)


def test_counted_marker_before_the_last_line_is_refused(run: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"id": "a", "held_out": false}\n{"complete": true, "n": 1}\n'
        '{"id": "b", "held_out": false}\n{"complete": true}\n',
        encoding="utf-8",
    )
    with pytest.raises(run.Refused, match="line 2: complete marker before the last line"):
        run.load_set(path)


def test_score_case_with_undeclared_metrics_is_a_case_error(
    run: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "s.jsonl").write_text(
        '{"id": "a", "held_out": false}\n{"complete": true}\n', encoding="utf-8"
    )
    prompts = REPO / "app" / "prompts"
    prompt = f"zz_unit_{uuid.uuid4().hex}"
    (prompts / f"{prompt}.md").write_text("synthetic\n", encoding="utf-8")
    try:
        step = run.Step(
            name="bot_intent",
            purpose="bot_intent",
            prompt=prompt,
            set_file="s.jsonl",
            metrics=("m",),
            run_case=lambda call, case: None,
            score_case=lambda case, out: {"other": True},
        )
        code = run.main(
            ["--step", "bot_intent", "--sets-dir", str(sets), "--out", str(tmp_path / "out")],
            client=object(),
            steps={"bot_intent": step},
        )
    finally:
        (prompts / f"{prompt}.md").unlink()
    assert code == 0
    report = next((tmp_path / "out").glob("*.json")).read_text(encoding="utf-8")
    assert '"a": "ValueError"' in report
    assert "m all 0/1" in capsys.readouterr().out


def test_cap_caught_by_the_step_still_stops_the_run(
    run: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app import llm as app_llm

    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "s.jsonl").write_text(
        '{"id": "a", "held_out": false}\n{"id": "b", "held_out": false}\n{"complete": true}\n',
        encoding="utf-8",
    )
    prompts = REPO / "app" / "prompts"
    prompt = f"zz_unit_{uuid.uuid4().hex}"
    (prompts / f"{prompt}.md").write_text("synthetic\n", encoding="utf-8")

    class Messages:
        def count_tokens(self, **request: object) -> object:
            return type("C", (), {"input_tokens": 10_000_000})()

        def create(self, **request: object) -> object:  # never reached: the cap refuses
            raise AssertionError("sent past the cap")

    client = type("Client", (), {"messages": Messages()})()

    def run_case(call: object, case: object) -> str:
        try:
            call([{"role": "user", "content": "x"}])  # type: ignore[operator]
        except app_llm.CapExceeded:
            return "fallback"
        return "model"

    try:
        step = run.Step(
            name="bot_intent",
            purpose="bot_intent",
            prompt=prompt,
            set_file="s.jsonl",
            metrics=("m",),
            run_case=run_case,
            score_case=lambda case, out: {"m": True},
        )
        code = run.main(
            ["--step", "bot_intent", "--sets-dir", str(sets), "--out", str(tmp_path / "out")],
            client=client,
            steps={"bot_intent": step},
        )
    finally:
        (prompts / f"{prompt}.md").unlink()
    assert code == 3
    report = next((tmp_path / "out").glob("*.json")).read_text(encoding="utf-8")
    assert '"stopped": "cap"' in report
    assert '"not_run_case_ids": [\n    "a",\n    "b"\n  ]' in report


def _week_case(case_id: str, held_out: bool) -> dict:
    dishes = [
        {
            "id": i,
            "name_en": f"Dish {i}",
            "name_ta": f"t{i}",
            "slots": ["lunch", "dinner"],
            "main_items": ["rice"],
            "repeat_gap_days": 3,
        }
        for i in range(1, 9)
    ]
    return {
        "id": case_id,
        "held_out": held_out,
        "monday": "2026-12-14",
        "catalog": {"dishes": dishes},
        "items": [{"item": "rice", "perishable": False, "always_stocked": True}],
        "pantry": [],
        "notes": [],
        "history": [],
        "locked": [],
    }


class _WeekClient:
    """A fake SDK client answering every week-plan request with the same plan."""

    def __init__(self, reason: str) -> None:
        import datetime as dt
        import json

        monday = dt.date(2026, 12, 14)
        order = [1, 2, 3, 4, 5, 6, 7, 8, 1, 2, 3, 4]
        slots = [
            (monday + dt.timedelta(days=i // 2), ("lunch", "dinner")[i % 2]) for i in range(12)
        ]
        text = json.dumps(
            {
                "slots": [
                    {
                        "date": d.isoformat(),
                        "slot": s,
                        "dish_id": dish,
                        "side_ids": [],
                        "reason": reason,
                    }
                    for (d, s), dish in zip(slots, order, strict=True)
                ]
            }
        )
        from types import SimpleNamespace as NS

        def create(**request: object) -> NS:
            return NS(
                stop_reason="end_turn",
                usage=NS(input_tokens=1000, output_tokens=300),
                content=[NS(type="text", text=text)],
            )

        self.messages = NS(count_tokens=lambda **r: NS(input_tokens=1000), create=create)


@pytest.mark.parametrize(
    ("reason", "kept"), [("Light today.", 1), ("Better than Dish 7 today.", 0)]
)
def test_week_plan_step_scores_code_checks(
    run: ModuleType, tmp_path: Path, reason: str, kept: int
) -> None:
    import json

    sets = tmp_path / "sets"
    (sets / "week_plan").mkdir(parents=True)
    lines = [json.dumps(_week_case("w1", False)), json.dumps(_week_case("w2", True))]
    (sets / "week_plan" / "weeks.jsonl").write_text(
        "\n".join([*lines, json.dumps({"complete": True})]) + "\n", encoding="utf-8"
    )
    out = tmp_path / "out"
    code = run.main(
        ["--step", "week_plan", "--sets-dir", str(sets), "--out", str(out)],
        client=_WeekClient(reason),
    )
    assert code == 0
    (report_path,) = out.glob("eval-*.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["case_ids"] == ["w1"] and report["errors"] == {}
    scores = report["scores"]
    assert scores["hard_rules"]["all"]["passed"] == 1
    assert scores["model_kept"]["all"]["passed"] == 1
    assert scores["reasons_true"]["all"]["passed"] == kept
    assert "Dish 7" not in report_path.read_text(encoding="utf-8")


def test_bill_name_key_and_category_fold(run: ModuleType) -> None:
    assert run._name_key("Snake Gourd (Pudalai) 2") == run._name_key("SNAKE GOURD(PUDALAI)-2")
    assert run._name_key("beans h") != run._name_key("beans")
    assert run._fold_category(" Vegetable ") == "veg"
    assert run._fold_category("Fruits") == "fruit"
    assert run._fold_category("dairy") == "dairy"
    assert run._fold_category(None) is None
