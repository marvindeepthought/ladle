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
    # E0 shipped it empty; I2 added item_normalization (16.7), P6 note_parse (6.4).
    assert set(run.STEPS) == {"item_normalization", "note_parse"}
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
