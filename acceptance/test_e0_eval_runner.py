"""E0 eval runner (GitHub issue #15, specs/issues.md E0).

Criteria (the issue's checks; E0 has no prd 12 ID, so the tests carry E0 plus a letter):
    E0a  fixture set -> report with run ID, commit, prompt hash, scores, case IDs and no case
         text.
    E0b  held-out cases excluded unless `--held-out`.
    E0c  a `--cap` above caps.yaml refused.

Interface contract: specs/tech-design.md 16.7 (with 7.1 and 16.1). These tests use only the
names it lists: `evals/run.py` loaded by path, `main(argv, *, client, steps, now)`, `STEPS`,
`Step`, the `Case` fields `id`, `held_out`, `data`, the `CaseCall` callable, the report fields,
the CLI flags and exit codes, and the `llm_calls` and `runs` tables of tech-design 4 / 7.1.
The tests in the "contract" block check the rest of 16.7 (refusals before anything is sent,
cap and spend-limit stops, case errors, `--check`, default paths, the test-only key), which the
three checks depend on.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Step: each test passes its own `steps={"bot_intent": Step(...)}`. `bot_intent` is used
  because it is a key of `per_run_usd` in evals/caps.yaml (0.50) and a top-level key of
  evals/bars.yaml, both Kirushanth's locked files; the tests read them, never change them.
- Prompt: the contract fixes `app/prompts/<name>.md` with no override, so each test writes a
  synthetic prompt file there named `zz_e0_acceptance_<hex>` and removes it afterwards (as the
  F3 tests do).
- Set file: the synthetic fixture `acceptance/fixtures/e0/toy_set.jsonl` (5 cases, 2 held
  out, interleaved), copied into a temp sets dir. Invalid sets are written per test.
- Every case field, the model's reply, the prompt text and every exception message carry a
  marker string; the report, stdout and stderr must contain none of them.
- `--check` prints `cases <n>, held out <m>`: 16.7 does not say whether n counts held-out
  cases, so n may be 5 (all) or 3 (those that would run); m must be 2.
- `dirty` is checked only as a bool: the test's own prompt file is untracked, and 16.7 does
  not say whether untracked files count.
- The model client is a fake with the two methods of 7.1; it records every request. No key is
  read and no network is used (the H7 plugin would fail the run).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
import sys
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
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e0" / "toy_set.jsonl"

STEP = "bot_intent"  # in evals/caps.yaml per_run_usd and evals/bars.yaml
PURPOSE = "bot_intent"  # app.llm.PURPOSES (tech-design 7.1): max_tokens 2,000 (12 Dec)
MAX_TOKENS = 2000
CAPS_YAML_CAP = 0.50  # evals/caps.yaml per_run_usd.bot_intent (Kirushanth's, locked 8 Dec)
SONNET = "claude-sonnet-5-5"
SET_FILE = "toy/set.jsonl"
METRICS = ("exact", "answered")

ALL_IDS = ["c01", "h01", "c02", "c03", "h02"]  # set order
TUNING_IDS = ["c01", "c02", "c03"]
HELD_OUT_IDS = ["h01", "h02"]
# What the fake model answers per case; the fixture's `expected` makes c02 the only miss.
MODEL_SAYS = {"c01": "yes", "h01": "yes", "c02": "yes", "c03": "yes", "h02": "no"}

# Markers: none of them may reach the report, stdout or stderr.
CASE_TEXT_MARKER = "E0CASETEXT"  # in every case's `text`
CASE_FIELD_MARKER = "E0CASEFIELD"  # in every case's `note` (a field the step never uses)
OUTPUT_MARKER = "E0MODELOUTPUT"  # in every fake model reply
PROMPT_MARKER = "E0PROMPTTEXT"  # in the prompt file
ERROR_MARKER = "E0ERRORMESSAGE"  # in every exception message
BAD_LINE_MARKER = "E0BADLINE"  # in invalid set lines
MARKERS = (
    CASE_TEXT_MARKER,
    CASE_FIELD_MARKER,
    OUTPUT_MARKER,
    PROMPT_MARKER,
    ERROR_MARKER,
    BAD_LINE_MARKER,
)

PROMPT_TEXT = f"{PROMPT_MARKER}: a synthetic E0 test prompt. Answer yes or no.\n"

REPORT_KEYS = {
    "run_id",
    "llm_run_id",
    "step",
    "purpose",
    "model",
    "prompt",
    "commit",
    "dirty",
    "held_out_included",
    "set",
    "case_ids",
    "not_run_case_ids",
    "errors",
    "scores",
    "failed_case_ids",
    "cap_usd",
    "cost_usd",
    "stopped",
    "started_at",
    "ended_at",
}
RUN_ID_RE = re.compile(r"^eval-\d{8}T\d{6}Z-[0-9a-f]{8}$")

FIXED_NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)

# Fake usage per call: 100 tokens counted and sent in, 2,000 out. With bot_intent's
# max_tokens of 2,000 the estimate and the charge are both 100 * $2/MTok + 2000 * $10/MTok.
COUNTED = 100
PER_CALL_USD = COUNTED * 2.0 / 1_000_000 + MAX_TOKENS * 10.0 / 1_000_000  # 0.0202


# ---------------------------------------------------------------------------------------------
# Fake model client (tech-design 7.1)


class FakeAPIError(Exception):
    """Stands in for an SDK error: classified only by `status_code` and message (7.1)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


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
    if isinstance(system, list):
        parts = []
        for block in system:
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            parts.append(text or "")
        return "".join(parts)
    return ""


@dataclass
class FakeMessages:
    fail_on: dict[str, BaseException] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    counted: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        self.counted.append(request)
        return SimpleNamespace(input_tokens=COUNTED)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        match = re.search(rf"{CASE_TEXT_MARKER} (\w+)", _user_text(request))
        assert match, "E0 test: the fake model got a message that is not a case's text"
        case_id = match.group(1)
        if case_id in self.fail_on:
            raise self.fail_on[case_id]
        return SimpleNamespace(
            id="msg_fake",
            type="message",
            role="assistant",
            model=SONNET,
            content=[SimpleNamespace(type="text", text=f"{MODEL_SAYS[case_id]} {OUTPUT_MARKER}")],
            stop_reason="end_turn",
            stop_sequence=None,
            usage=SimpleNamespace(
                input_tokens=COUNTED,
                output_tokens=MAX_TOKENS,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )

    def case_ids_sent(self) -> list[str]:
        ids = []
        for request in self.created:
            match = re.search(rf"{CASE_TEXT_MARKER} (\w+)", _user_text(request))
            ids.append(match.group(1) if match else "?")
        return ids


class FakeClient:
    def __init__(self, fail_on: dict[str, BaseException] | None = None) -> None:
        self.messages = FakeMessages(dict(fail_on or {}))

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
# Harness: runner module, prompt file, sets dir, output paths


@dataclass
class Outcome:
    code: int
    out: str
    err: str


@dataclass
class E0:
    loaded: ModuleType | None
    load_error: str
    tmp: Path
    sets_dir: Path
    out_dir: Path
    db_path: Path
    prompt_name: str
    capsys: pytest.CaptureFixture[str]
    seen: list[Any] = field(default_factory=list)  # Case objects the step received

    @property
    def run(self) -> ModuleType:
        if self.loaded is None:
            pytest.fail(self.load_error)
        return self.loaded

    @property
    def set_path(self) -> Path:
        return self.sets_dir / SET_FILE

    def step(
        self,
        *,
        name: str = STEP,
        prompt: str | None = None,
        raise_on: tuple[str, ...] = (),
    ) -> Any:
        seen = self.seen

        def run_case(call: Any, case: Any) -> Any:
            seen.append(case)
            if case.id in raise_on:
                raise ValueError(f"{ERROR_MARKER} step parse error on {case.data['text']}")
            result = call([{"role": "user", "content": case.data["text"]}])
            texts = [getattr(b, "text", "") for b in result.message.content]
            return "".join(texts)

        def score_case(case: Any, output: Any) -> dict[str, bool]:
            words = str(output).split()
            return {
                "exact": bool(words) and words[0] == case.data["expected"],
                "answered": bool(words),
            }

        return self.run.Step(
            name=name,
            purpose=PURPOSE,
            prompt=prompt or self.prompt_name,
            set_file=SET_FILE,
            metrics=METRICS,
            run_case=run_case,
            score_case=score_case,
        )

    def argv(self, *extra: str, step: str = STEP, paths: bool = True) -> list[str]:
        argv = ["--step", step]
        if paths:
            argv += [
                "--sets-dir",
                str(self.sets_dir),
                "--out",
                str(self.out_dir),
                "--db",
                str(self.db_path),
            ]
        return argv + list(extra)

    def main(
        self,
        argv: list[str],
        client: Any,
        steps: Any = "default",
    ) -> Outcome:
        if steps == "default":
            steps = {STEP: self.step()}
        self.capsys.readouterr()
        try:
            code = self.run.main(argv, client=client, steps=steps, now=Clock(FIXED_NOW))
        except SystemExit as exc:  # tolerated; the contract says main returns the code
            code = exc.code if isinstance(exc.code, int) else 2
        captured = self.capsys.readouterr()
        return Outcome(code, captured.out, captured.err)

    def reports(self, out_dir: Path | None = None) -> list[Path]:
        folder = out_dir or self.out_dir
        return sorted(folder.glob("*.json")) if folder.exists() else []

    def only_report(self, out_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
        reports = self.reports(out_dir)
        assert len(reports) == 1, f"E0a: expected one report file, found {len(reports)}"
        return reports[0], json.loads(reports[0].read_text(encoding="utf-8"))

    def llm_rows(self, db_path: Path | None = None) -> list[dict[str, Any]]:
        path = db_path or self.db_path
        if not path.exists():
            return []
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if "llm_calls" not in names:
                return []
            return [dict(r) for r in conn.execute("SELECT * FROM llm_calls ORDER BY id")]

    def run_row(self, run_id: int, db_path: Path | None = None) -> dict[str, Any]:
        with sqlite3.connect(db_path or self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        assert row is not None, f"E0: no runs row with id {run_id}"
        return dict(row)


def _load_runner() -> tuple[ModuleType | None, str]:
    """Load evals/run.py by path. A failure is reported by the test, not the fixture."""
    if not RUN_PY.exists():
        return None, "E0: evals/run.py does not exist (tech-design 16.7)"
    name = f"ladle_e0_run_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, RUN_PY)
    if spec is None or spec.loader is None:
        return None, "E0: evals/run.py cannot be loaded by path"
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module through sys.modules
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        return None, f"E0: evals/run.py cannot be loaded by path: {exc!r}"
    for public in ("main", "Step", "STEPS"):
        if not hasattr(module, public):
            sys.modules.pop(name, None)
            return None, f"E0: evals/run.py has no `{public}` (tech-design 16.7)"
    return module, ""


@pytest.fixture
def e0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[E0]:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "LADLE_TEST_ANTHROPIC_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LADLE_EVALS_DIR", raising=False)
    monkeypatch.chdir(REPO)  # 16.7: run from the repo root

    prompts = REPO / "app" / "prompts"
    made_folder = not prompts.exists()
    prompts.mkdir(parents=True, exist_ok=True)
    prompt_name = f"zz_e0_acceptance_{uuid.uuid4().hex}"
    prompt_path = prompts / f"{prompt_name}.md"
    prompt_path.write_bytes(PROMPT_TEXT.encode())

    sets_dir = tmp_path / "sets"
    (sets_dir / "toy").mkdir(parents=True)
    shutil.copyfile(FIXTURE, sets_dir / SET_FILE)
    out_dir = tmp_path / "out"

    run, load_error = _load_runner()
    try:
        yield E0(
            loaded=run,
            load_error=load_error,
            tmp=tmp_path,
            sets_dir=sets_dir,
            out_dir=out_dir,
            db_path=out_dir / "evals.db",
            prompt_name=prompt_name,
            capsys=capsys,
        )
    finally:
        if run is not None:
            sys.modules.pop(run.__name__, None)
        prompt_path.unlink(missing_ok=True)
        if made_folder and prompts.exists() and not any(prompts.iterdir()):
            prompts.rmdir()


def _git_head() -> str | None:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return done.stdout.strip()


def _assert_no_case_text(where: str, text: str) -> None:
    for marker in MARKERS:
        assert marker not in text, f"E0a: {where} carries case, model, prompt or error text"


def _iso_utc(value: Any) -> datetime:
    assert isinstance(value, str), f"E0a: timestamp is not a string: {value!r}"
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(0), f"E0a: timestamp is not UTC: {value}"
    return parsed


def _slice(report: dict[str, Any], metric: str, name: str) -> dict[str, Any]:
    scores = report["scores"]
    assert metric in scores, f"E0a: no scores for metric {metric}"
    assert name in scores[metric], f"E0a: no {name} slice for metric {metric}"
    return dict(scores[metric][name])


def _assert_slice(report: dict[str, Any], metric: str, name: str, passed: int, total: int) -> None:
    got = _slice(report, metric, name)
    assert got["passed"] == passed and got["total"] == total, (
        f"E0a: {metric}/{name} is {got['passed']}/{got['total']}, expected {passed}/{total}"
    )
    if total == 0:
        assert got["rate"] is None, f"E0a: {metric}/{name} rate must be null when total is 0"
    else:
        assert got["rate"] == pytest.approx(passed / total)


def _failed(report: dict[str, Any], metric: str) -> list[str]:
    return sorted(report["failed_case_ids"].get(metric, []))


def _assert_refused(e0: E0, outcome: Outcome, client: FakeClient, what: str) -> None:
    assert outcome.code == 2, f"{what}: expected exit 2 (refused), got {outcome.code}"
    reason = outcome.err.strip()
    assert reason, f"{what}: no reason on stderr"
    assert len(reason.splitlines()) == 1, f"{what}: the reason must be one line:\n{reason}"
    assert not client.touched, f"{what}: the model client was used before the refusal"
    assert e0.reports() == [], f"{what}: a report was written for a refused run"
    assert e0.llm_rows() == [], f"{what}: an llm_calls row was written for a refused run"
    _assert_no_case_text("stderr", outcome.err)
    _assert_no_case_text("stdout", outcome.out)


# ---------------------------------------------------------------------------------------------
# E0a: fixture set -> report with run ID, commit, prompt hash, scores, case IDs, no case text


def test_E0a_report_has_run_id_commit_prompt_hash_scores_and_case_ids(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv(), client)

    assert outcome.code == 0, f"E0a: a complete run must exit 0, got {outcome.code}\n{outcome.err}"
    path, report = e0.only_report()

    assert set(report) == REPORT_KEYS, (
        f"E0a: report fields differ from 16.7: extra {sorted(set(report) - REPORT_KEYS)}, "
        f"missing {sorted(REPORT_KEYS - set(report))}"
    )
    assert RUN_ID_RE.match(report["run_id"]), f"E0a: bad run_id {report['run_id']!r}"
    assert path.name == f"{report['run_id']}.json", "E0a: report file is not <out>/<run_id>.json"

    assert report["commit"] == _git_head(), "E0a: commit is not `git rev-parse HEAD`"
    assert isinstance(report["dirty"], bool), "E0a: dirty must be a bool"

    prompt_bytes = (REPO / "app" / "prompts" / f"{e0.prompt_name}.md").read_bytes()
    assert report["prompt"] == {
        "name": e0.prompt_name,
        "sha256": hashlib.sha256(prompt_bytes).hexdigest(),
    }, "E0a: prompt must be {name, sha256 of the prompt file's bytes}"

    assert report["step"] == STEP
    assert report["purpose"] == PURPOSE
    assert report["model"] == SONNET
    assert all(r.get("model") == SONNET for r in client.messages.created)
    assert report["held_out_included"] is False

    set_bytes = e0.set_path.read_bytes()
    assert report["set"] == {
        "file": SET_FILE,
        "sha256": hashlib.sha256(set_bytes).hexdigest(),
        "cases": len(ALL_IDS),
        "held_out": len(HELD_OUT_IDS),
    }, f"E0a: set block wrong: {report['set']}"

    assert report["case_ids"] == TUNING_IDS, "E0a: case_ids must be the cases run, in set order"
    assert report["not_run_case_ids"] == []
    assert report["errors"] == {}
    assert report["stopped"] is None

    for metric in METRICS:
        assert set(report["scores"][metric]) == {"all"}, (
            "E0a: without --held-out the only slice is `all`"
        )
    _assert_slice(report, "exact", "all", 2, 3)
    _assert_slice(report, "answered", "all", 3, 3)
    assert _failed(report, "exact") == ["c02"]
    assert _failed(report, "answered") == []

    # The eval run went through llm.py: one runs row of kind eval at the caps.yaml cap, and
    # every llm_calls row belongs to it, with the step's purpose and prompt hash.
    assert report["cap_usd"] == pytest.approx(CAPS_YAML_CAP)
    run_row = e0.run_row(report["llm_run_id"])
    assert run_row["kind"] == "eval"
    assert run_row["cap_usd"] == pytest.approx(CAPS_YAML_CAP)
    assert run_row["ended_at"] is not None and run_row["outcome"] == "ok"
    rows = e0.llm_rows()
    assert len(rows) == len(TUNING_IDS), "E0a: one model call per case run"
    for row in rows:
        assert row["run_id"] == report["llm_run_id"]
        assert row["purpose"] == PURPOSE
        assert row["prompt_name"] == e0.prompt_name
        assert row["prompt_sha256"] == report["prompt"]["sha256"]
    assert report["cost_usd"] == pytest.approx(sum(r["cost_usd"] for r in rows))
    assert report["cost_usd"] == pytest.approx(PER_CALL_USD * len(TUNING_IDS))
    assert all(_system_text(r) == PROMPT_TEXT for r in client.messages.created), (
        "E0a: CaseCall must send the step's prompt as the system prompt"
    )

    started, ended = _iso_utc(report["started_at"]), _iso_utc(report["ended_at"])
    assert started <= ended

    assert str(path) in outcome.out or path.name in outcome.out, "E0a: stdout must give the path"
    lines = {line.strip() for line in outcome.out.splitlines()}
    assert "exact all 2/3" in lines, (
        f"E0a: stdout lacks `metric slice passed/total`:\n{outcome.out}"
    )
    assert "answered all 3/3" in lines


def test_E0a_report_and_output_carry_no_case_text(e0: E0) -> None:
    # c02 fails inside llm.py (an API error whose message carries a marker), c03 fails in the
    # step's own parsing (also with a marker); neither message may reach the report or output.
    client = FakeClient(fail_on={"c02": FakeAPIError(500, f"{ERROR_MARKER} upstream failure")})
    steps = {STEP: e0.step(raise_on=("c03",))}
    outcome = e0.main(e0.argv("--held-out"), client, steps)

    assert outcome.code == 0, f"E0a: case errors must not stop the run, got {outcome.code}"
    path, report = e0.only_report()
    _assert_no_case_text("the report", path.read_text(encoding="utf-8"))
    _assert_no_case_text("stdout", outcome.out)
    _assert_no_case_text("stderr", outcome.err)

    # Case IDs are allowed and must be there.
    assert report["case_ids"] == ALL_IDS
    assert set(report["errors"]) == {"c02", "c03"}
    assert report["errors"]["c03"] == "ValueError", "E0a: errors hold the class name only"
    assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", report["errors"]["c02"]), (
        "E0a: errors hold the exception class name only"
    )
    # An errored case fails on every metric; the run goes on.
    for metric in METRICS:
        assert {"c02", "c03"} <= set(_failed(report, metric)), (
            f"E0a: errored cases must fail {metric}"
        )
    _assert_slice(report, "answered", "all", 3, 5)
    assert report["stopped"] is None
    assert "h02" in client.messages.case_ids_sent(), "E0a: the run must go on after an error"


# ---------------------------------------------------------------------------------------------
# E0b: held-out excluded unless --held-out


def test_E0b_held_out_cases_never_reach_the_step_or_model_by_default(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv(), client)

    assert outcome.code == 0, outcome.err
    seen_ids = [case.id for case in e0.seen]
    assert seen_ids == TUNING_IDS, f"E0b: the step received {seen_ids}, held-out must be dropped"
    assert all(case.held_out is False for case in e0.seen)
    for case in e0.seen:
        assert "id" not in case.data and "held_out" not in case.data, (
            "E0b: Case.data is the line without id and held_out"
        )
        assert set(case.data) == {"text", "expected", "note"}
    sent = client.messages.case_ids_sent()
    assert not set(sent) & set(HELD_OUT_IDS), "E0b: a held-out case was sent to the model"
    for request in client.messages.counted + client.messages.created:
        dumped = json.dumps(request, default=str)
        assert "h01" not in dumped and "h02" not in dumped, "E0b: held-out text reached a request"

    _, report = e0.only_report()
    assert report["held_out_included"] is False
    assert report["set"]["held_out"] == len(HELD_OUT_IDS), "E0b: the report counts held-out"
    assert report["set"]["cases"] == len(ALL_IDS)
    assert not set(report["case_ids"]) & set(HELD_OUT_IDS)
    assert not set(report["not_run_case_ids"]) & set(HELD_OUT_IDS), (
        "E0b: held-out cases are dropped at load, not listed as not run"
    )
    for metric in METRICS:
        assert set(report["scores"][metric]) == {"all"}
        assert _slice(report, metric, "all")["total"] == len(TUNING_IDS)


def test_E0b_held_out_flag_runs_every_case_and_scores_per_slice(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--held-out"), client)

    assert outcome.code == 0, outcome.err
    assert [case.id for case in e0.seen] == ALL_IDS
    assert client.messages.case_ids_sent() == ALL_IDS

    _, report = e0.only_report()
    assert report["held_out_included"] is True
    assert report["case_ids"] == ALL_IDS
    for metric in METRICS:
        assert set(report["scores"][metric]) == {"all", "tuning", "held_out"}
    _assert_slice(report, "exact", "all", 4, 5)
    _assert_slice(report, "exact", "tuning", 2, 3)
    _assert_slice(report, "exact", "held_out", 2, 2)
    _assert_slice(report, "answered", "held_out", 2, 2)
    lines = {line.strip() for line in outcome.out.splitlines()}
    assert {"exact all 4/5", "exact tuning 2/3", "exact held_out 2/2"} <= lines, outcome.out


# ---------------------------------------------------------------------------------------------
# E0c: a --cap above caps.yaml refused


@pytest.mark.parametrize("cap", ["0.51", "1", "100"])
def test_E0c_cap_above_caps_yaml_is_refused(e0: E0, cap: str) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--cap", cap), client)
    _assert_refused(e0, outcome, client, f"E0c (--cap {cap} > caps.yaml {CAPS_YAML_CAP})")


@pytest.mark.parametrize("cap", ["0", "-0.1"])
def test_E0c_cap_not_above_zero_is_refused(e0: E0, cap: str) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--cap", cap), client)
    _assert_refused(e0, outcome, client, f"E0c (--cap {cap})")


def test_E0c_cap_above_caps_yaml_is_refused_in_check_mode(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--check", "--cap", "0.51"), client)
    _assert_refused(e0, outcome, client, "E0c (--check --cap 0.51)")


@pytest.mark.parametrize("cap", ["0.2", "0.5"])
def test_E0c_cap_at_or_below_caps_yaml_is_the_run_cap(e0: E0, cap: str) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--cap", cap), client)

    assert outcome.code == 0, f"E0c: --cap {cap} is within caps.yaml and must run\n{outcome.err}"
    _, report = e0.only_report()
    assert report["cap_usd"] == pytest.approx(float(cap))
    assert e0.run_row(report["llm_run_id"])["cap_usd"] == pytest.approx(float(cap)), (
        "E0c: the eval run must be started with the lowered cap"
    )


def test_E0c_custom_caps_file_value_bounds_the_cap(e0: E0) -> None:
    caps = e0.tmp / "caps.yaml"
    caps.write_text(f"per_issue_eval_usd: 3.00\nper_run_usd:\n  {STEP}: 0.10\n", encoding="utf-8")
    client = FakeClient()
    outcome = e0.main(e0.argv("--caps", str(caps), "--cap", "0.2"), client)
    _assert_refused(e0, outcome, client, "E0c (--cap 0.2 over a --caps file value of 0.10)")


# ---------------------------------------------------------------------------------------------
# Contract (16.7): cap and spend-limit stops


def test_E0_contract_cap_reached_stops_the_run_with_exit_3(e0: E0) -> None:
    # Room for one call only: est 0.0202 fits under 0.03, a second one (0.0404) does not.
    client = FakeClient()
    outcome = e0.main(e0.argv("--held-out", "--cap", "0.03"), client)

    assert outcome.code == 3, f"16.7: a cap stop exits 3, got {outcome.code}\n{outcome.err}"
    assert client.messages.case_ids_sent() == ["c01"], "16.7: nothing is sent past the cap"
    _, report = e0.only_report()
    assert report["stopped"] == "cap"
    assert report["case_ids"] == ["c01"]
    assert report["not_run_case_ids"] == ["h01", "c02", "c03", "h02"], (
        "16.7: the capped case and the rest are listed as not run, in set order"
    )
    _assert_slice(report, "exact", "all", 1, 1)
    _assert_slice(report, "exact", "tuning", 1, 1)
    _assert_slice(report, "exact", "held_out", 0, 0)
    for metric in METRICS:
        assert not set(_failed(report, metric)) & {"h01", "c02", "c03", "h02"}, (
            "16.7: cases not run are left out of every slice"
        )
    run_row = e0.run_row(report["llm_run_id"])
    assert run_row["outcome"] == "stopped" and run_row["ended_at"] is not None
    assert report["cost_usd"] == pytest.approx(PER_CALL_USD)


def test_E0_contract_spend_limit_stops_the_run_with_exit_3(e0: E0) -> None:
    client = FakeClient(fail_on={"c02": FakeAPIError(402, f"spend limit reached {ERROR_MARKER}")})
    outcome = e0.main(e0.argv(), client)

    assert outcome.code == 3, f"16.7: a spend-limit stop exits 3, got {outcome.code}"
    _, report = e0.only_report()
    assert report["stopped"] == "spend_limit"
    assert report["case_ids"] == ["c01"]
    assert report["not_run_case_ids"] == ["c02", "c03"]
    assert "c03" not in client.messages.case_ids_sent()
    assert e0.run_row(report["llm_run_id"])["outcome"] == "stopped"
    _assert_no_case_text("the report", json.dumps(report))
    _assert_no_case_text("stderr", outcome.err)


# ---------------------------------------------------------------------------------------------
# Contract (16.7): checks before anything is sent


def test_E0_contract_step_not_in_registry_is_refused(e0: E0) -> None:
    client = FakeClient()
    # note_parse is in caps.yaml and bars.yaml but not in this registry.
    outcome = e0.main(e0.argv(step="note_parse"), client)
    _assert_refused(e0, outcome, client, "16.7 (step not in registry)")


def test_E0_contract_module_registry_is_used_when_steps_is_none(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv(step="zz_not_a_registered_step"), client, steps=None)
    _assert_refused(e0, outcome, client, "16.7 (steps=None, unknown step)")


def test_E0_contract_step_without_caps_entry_is_refused(e0: E0) -> None:
    caps = e0.tmp / "caps.yaml"
    caps.write_text("per_issue_eval_usd: 3.00\nper_run_usd:\n  note_parse: 0.20\n", "utf-8")
    client = FakeClient()
    outcome = e0.main(e0.argv("--caps", str(caps)), client)
    _assert_refused(e0, outcome, client, "16.7 (step not in caps.yaml per_run_usd)")


def test_E0_contract_step_without_locked_bar_is_refused(e0: E0) -> None:
    bars = e0.tmp / "bars.yaml"
    bars.write_text("note_parse: { type_and_date: '>= 90%' }\n", encoding="utf-8")
    client = FakeClient()
    outcome = e0.main(e0.argv("--bars", str(bars)), client)
    _assert_refused(e0, outcome, client, "16.7 (step not a top-level key of bars.yaml)")


def test_E0_contract_no_sets_dir_is_refused(e0: E0) -> None:
    client = FakeClient()
    argv = ["--step", STEP, "--out", str(e0.out_dir), "--db", str(e0.db_path)]
    outcome = e0.main(argv, client)
    _assert_refused(e0, outcome, client, "16.7 (no --sets-dir and LADLE_EVALS_DIR unset)")


def test_E0_contract_missing_set_file_is_refused(e0: E0) -> None:
    e0.set_path.unlink()
    client = FakeClient()
    outcome = e0.main(e0.argv(), client)
    _assert_refused(e0, outcome, client, "16.7 (set file missing)")


def test_E0_contract_missing_prompt_file_is_refused(e0: E0) -> None:
    client = FakeClient()
    steps = {STEP: e0.step(prompt=f"zz_e0_missing_{uuid.uuid4().hex}")}
    outcome = e0.main(e0.argv(), client, steps)
    _assert_refused(e0, outcome, client, "16.7 (prompt file missing)")


def _case(case_id: str, held_out: Any = False) -> str:
    return json.dumps(
        {"id": case_id, "held_out": held_out, "text": f"{BAD_LINE_MARKER} x", "expected": "yes"}
    )


COMPLETE = '{"complete": true}'

# (label, set lines, 1-based number of the bad line or None)
INVALID_SETS = [
    ("no complete marker", [_case("a1"), _case("a2")], None),
    ("marker not last", [_case("a1"), COMPLETE, _case("a2")], None),
    ("line not JSON", [_case("a1"), f"{BAD_LINE_MARKER} not json", _case("a3"), COMPLETE], 2),
    ("line not an object", [_case("a1"), json.dumps([BAD_LINE_MARKER]), COMPLETE], 2),
    (
        "missing id",
        [_case("a1"), json.dumps({"held_out": False, "text": BAD_LINE_MARKER}), COMPLETE],
        2,
    ),
    ("empty id", [_case("a1"), _case(""), COMPLETE], 2),
    ("duplicate id", [_case("a1"), _case("a2"), _case("a1"), COMPLETE], 3),
    ("held_out not bool", [_case("a1"), _case("a2", held_out="false"), COMPLETE], 2),
    (
        "held_out missing",
        [_case("a1"), json.dumps({"id": "a2", "text": BAD_LINE_MARKER}), COMPLETE],
        2,
    ),
]


@pytest.mark.parametrize(
    ("label", "lines", "bad_line"), INVALID_SETS, ids=[s[0] for s in INVALID_SETS]
)
def test_E0_contract_invalid_set_file_is_refused_naming_the_line_only(
    e0: E0, label: str, lines: list[str], bad_line: int | None
) -> None:
    e0.set_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    client = FakeClient()
    outcome = e0.main(e0.argv(), client)
    _assert_refused(e0, outcome, client, f"16.7 (invalid set: {label})")
    if bad_line is not None:
        assert re.search(rf"\b{bad_line}\b", outcome.err), (
            f"16.7: the refusal must name line {bad_line}: {outcome.err.strip()}"
        )
    assert e0.seen == [], "16.7: no case may reach the step from an invalid set"


def test_E0_contract_real_client_needs_the_test_key_not_the_prod_key(
    e0: E0, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A prod-style key in the environment must never be used (built from pieces so the
    # secret scan does not fire on the fixture). With no test key the run is refused, before
    # any client exists: building one from this key would reach the network and H7 fails it.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-" + "ant-" + "api03-" + "e0fake" * 8)
    monkeypatch.delenv("LADLE_TEST_ANTHROPIC_KEY", raising=False)
    outcome = e0.main(e0.argv(), client=None)
    assert outcome.code == 2, f"16.7: no LADLE_TEST_ANTHROPIC_KEY must exit 2, got {outcome.code}"
    assert outcome.err.strip(), "16.7: no reason on stderr"
    assert e0.reports() == []
    assert e0.llm_rows() == []
    assert "e0fake" not in outcome.err + outcome.out


# ---------------------------------------------------------------------------------------------
# Contract (16.7): --check and default paths


def test_E0_contract_check_mode_counts_cases_and_sends_nothing(e0: E0) -> None:
    client = FakeClient()
    outcome = e0.main(e0.argv("--check"), client)

    assert outcome.code == 0, f"16.7: --check on a valid set exits 0\n{outcome.err}"
    match = re.search(r"cases (\d+), held out (\d+)", outcome.out)
    assert match, f"16.7: --check must print `cases <n>, held out <m>`:\n{outcome.out}"
    assert int(match.group(1)) in (len(ALL_IDS), len(TUNING_IDS))
    assert int(match.group(2)) == len(HELD_OUT_IDS)
    assert not client.touched, "16.7: --check uses no client"
    assert not e0.db_path.exists(), "16.7: --check opens no database"
    assert e0.reports() == [], "16.7: --check writes no report"
    assert e0.seen == []
    _assert_no_case_text("stdout", outcome.out)


def test_E0_contract_check_mode_needs_no_key(e0: E0) -> None:
    outcome = e0.main(e0.argv("--check"), client=None)
    assert outcome.code == 0, f"16.7: --check needs no key or client\n{outcome.err}"
    assert not e0.db_path.exists()


def test_E0_contract_default_paths_come_from_the_sets_dir(
    e0: E0, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LADLE_EVALS_DIR", str(e0.sets_dir))
    client = FakeClient()
    outcome = e0.main(e0.argv(paths=False), client)

    assert outcome.code == 0, f"16.7: defaults from LADLE_EVALS_DIR must work\n{outcome.err}"
    reports_dir = e0.sets_dir / "reports"
    _, report = e0.only_report(reports_dir)
    db_path = reports_dir / "evals.db"
    assert db_path.exists(), "16.7: --db defaults to <out>/evals.db"
    assert e0.run_row(report["llm_run_id"], db_path)["kind"] == "eval"
    assert len(e0.llm_rows(db_path)) == len(TUNING_IDS)
