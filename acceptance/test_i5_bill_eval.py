"""E2 Bill eval (GitHub issue #45, specs/issues.md E2): criterion I5.

Criterion (prd 12 Intake):
    I5  Eval: intake eval set scores at or above the bars you set (stage 7), held-out slice
        scored once. The issue's check: "I5 once the set has 15 bills/orders".

What a CI test can and cannot check. The scores themselves come from a paid run on
Kirushanth's private set (16.1: 15 real bills and orders, 4 held out), in a Claude eval session
he asks for; CI never calls a model and never sees that set. "Held-out slice scored once" is
not enforced by the runner either (16.7, "Not enforced by the runner"). So these tests check
the instrument that run depends on, with a fake model and a synthetic set built in a temp
folder: the `bill_extraction` step exists as 16.7 names it, refuses a malformed case before
anything is sent, sends the exact prod extraction request, scores each photo by the 16.7 rules
for the four metrics his bars name (`evals/bars.yaml` `bill_extraction`), and gives the
held-out slice only with `--held-out`.

Interface contract: specs/tech-design.md 16.7 (runner, the E2 additions `Step.check_case` and
`Case.sets_dir`, and the step `bill_extraction`), with 6.7 (`extract.extract_bill`,
`OUTPUT_FORMAT`, `BillRead`), 6.2 (`intake.validate`) and 7.1 (`LLM`, the fake client's two
methods). Names used: `evals/run.py` loaded by path, `main(argv, *, client, steps, now)`,
`STEPS`, `Step` fields, the report fields, `app.llm.LLM`, `app.extract.extract_bill`.

Test-author choices where the contract is open (stated so a reviewer can check them):
- Photos are the synthetic drawn bill `acceptance/fixtures/i4/bill_valid.png` (listed in
  `acceptance/fixtures/SYNTHETIC`) with a per-case marker appended after its bytes, so the fake
  model can tell which photo it was sent. Nothing checks image contents (16.7 does not ask).
  The set file is written per test into a temp sets dir; names and prices are invented.
- The fake model answers the 6.7 schema as one JSON text block (as the I4 harness does); a
  `refusal` stop and a text that is not JSON stand for `unreadable`.
- "Same request as prod" is checked by sending the same photo through `extract.extract_bill`
  on an `LLM` over the eval's own (already migrated) database and comparing the two requests
  the fake received: messages, system prompt, model, max_tokens, output schema, no tools.
- A refused case is put second in the set, so the stderr line must say `case 2:`; the photo
  names and line names carry markers that must not reach stdout, stderr or the report.
- 16.7 says the 7 MB of 6.7; 6.7 sets `MAX_PHOTO_BYTES = 7_000_000`, so 7,000,000 bytes pass
  and 7,000,001 are refused.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
import uuid
from base64 import b64decode
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN_PY = REPO / "evals" / "run.py"
BILL_PNG = Path(__file__).resolve().parent / "fixtures" / "i4" / "bill_valid.png"

STEP = "bill_extraction"
SET_FILE = "bills/bills.jsonl"
METRICS = ("line_f1", "total", "category", "invented_lines")
CAPS_YAML_CAP = 1.00  # evals/caps.yaml per_run_usd.bill_extraction (Kirushanth's, locked)
MAX_PHOTO_BYTES = 7_000_000  # tech-design 6.7

FIXED_NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
COUNTED = 1000  # fake input tokens; estimate per call 1000 * $2/MTok + 4000 * $10/MTok = $0.042

# Markers that must never reach stdout, stderr or the report (16.7: no case text).
PHOTO_MARKER = "i5photo"  # in every photo file name
NAME_MARKER = "duskpea"  # in expected and got line names (case-folded check)
OUTPUT_MARKER = "I5MODELOUTPUT"  # in fake model text


# ---------------------------------------------------------------------------------------------
# Synthetic labels (invented items and prices)


def ln(
    raw_name: str, qty: float | None, unit: str | None, price: float, category: str | None
) -> dict[str, Any]:
    return {"raw_name": raw_name, "qty": qty, "unit": unit, "price": price, "category": category}


L1 = ln("Duskpea Loose", 2, "kg", 600.0, "veg")
L2 = ln("Emberleaf Bunch", 4, "bunch", 400.0, "veg")
L3 = ln("Quillgrain 1kg", None, None, 234.5, "staple")
BASE = [L1, L2, L3]
BASE_TOTAL = 1234.5

WORDS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
TEN = [ln(f"Mossbean {w}", 1, "pc", 10.0 * (i + 1), "veg") for i, w in enumerate(WORDS)]
TEN_TOTAL = 550.0


def with_(line: dict[str, Any], **over: Any) -> dict[str, Any]:
    out = dict(line)
    out.update(over)
    return out


def read(lines: list[dict[str, Any]], total: float | None) -> dict[str, Any]:
    """A model answer in the 6.7 extraction schema."""
    return {
        "is_bill": True,
        "store": "Lantern Lane Greens",
        "purchased_on": "2026-12-12",
        "order_ref": None,
        "total": total,
        "lines": [dict(x) for x in lines],
    }


NOT_BILL = {
    "is_bill": False,
    "store": None,
    "purchased_on": None,
    "order_ref": None,
    "total": None,
    "lines": [],
}


@dataclass
class Spec:
    """One synthetic case: its labels, what the fake model answers, and the 16.7 verdicts."""

    expected_lines: list[dict[str, Any]]
    expected_total: float
    answer: Any  # a dict (schema JSON), "notjson" or "refusal"
    verdict: tuple[bool, bool, bool, bool]  # line_f1, total, category, invented_lines
    media_type: str = "image/png"
    kind: str = "bill"
    held_out: bool = False


T, F = True, False

TEN_BOUNDARY = [dict(x) for x in TEN]
TEN_BOUNDARY[9] = with_(TEN[9], price=105.0)  # 9 of 10 pairs: F1 = 18/20 = 0.90
TEN_BOUNDARY[8] = with_(TEN[8], category="fruit")  # 9 of 10 categories: 90%

TEN_BELOW = [dict(x) for x in TEN]
TEN_BELOW[9] = with_(TEN[9], price=105.0)
TEN_BELOW[8] = with_(TEN[8], price=95.0)  # 8 of 10 pairs: F1 = 0.80
TEN_BELOW[7] = with_(TEN[7], category="fruit")
TEN_BELOW[6] = with_(TEN[6], category="fruit")  # 8 of 10 categories: 80%

DUP = ln("Duskpea Loose", 1, "kg", 300.0, "veg")

CASES: dict[str, Spec] = {
    "exact": Spec(BASE, BASE_TOTAL, read(BASE, BASE_TOTAL), (T, T, T, T)),
    # Name keys fold case and drop non-alphanumerics; qty within 0.001, price within 0.01.
    "fold": Spec(
        BASE,
        BASE_TOTAL,
        read(
            [
                with_(L1, raw_name="DUSKPEA-LOOSE", qty=2.0005, price=600.004, category="VEG"),
                with_(L2, raw_name="emberleaf  bunch!"),
                with_(L3, raw_name="QUILLGRAIN 1 KG", category="Staple"),
            ],
            1234.505,
        ),
        (T, T, T, T),
    ),
    "reordered": Spec(BASE, BASE_TOTAL, read([L3, L1, L2], BASE_TOTAL), (T, T, T, T)),
    # One expected line not read: F1 = 4/5; categories 2 of 3.
    "missing": Spec(BASE, BASE_TOTAL, read([L1, L2], BASE_TOTAL), (F, T, F, T)),
    # One invented line: F1 = 6/7.
    "extra": Spec(
        BASE,
        BASE_TOTAL,
        read([*BASE, ln("Zq Extra Pack", 1, "pc", 10.0, "veg")], BASE_TOTAL),
        (F, T, T, F),
    ),
    # A price off by 0.02 is no match (F1 = 4/6); category still pairs by name alone.
    "price_off": Spec(
        BASE, BASE_TOTAL, read([with_(L1, price=600.02), L2, L3], BASE_TOTAL), (F, T, T, T)
    ),
    # qty must be null on both sides or within 0.001.
    "qty_null": Spec(
        BASE,
        BASE_TOTAL,
        read([with_(L1, qty=None), L2, with_(L3, qty=1)], BASE_TOTAL),
        (F, T, T, T),
    ),
    # Total off by 0.5 and intake.validate is ok (within ₹2): not matched, not flagged.
    "total_wrong_valid": Spec(BASE, BASE_TOTAL, read(BASE, 1234.0), (T, F, T, T)),
    # Total off and the lines don't add up to it: validate flags it, so total passes.
    "total_flagged": Spec(BASE, BASE_TOTAL, read(BASE, 1500.0), (T, T, T, T)),
    # No total read: validate is not ok (flagged), so total passes.
    "total_missing": Spec(BASE, BASE_TOTAL, read(BASE, None), (T, T, T, T)),
    # Category folding on both sides: vegetable(s) -> veg, fruits -> fruit, case-folded.
    "category_fold": Spec(
        [with_(L1, category="Vegetables"), with_(L2, category="fruit"), L3],
        BASE_TOTAL,
        read(
            [
                with_(L1, category="Vegetable"),
                with_(L2, category="FRUITS"),
                with_(L3, category="Staple"),
            ],
            BASE_TOTAL,
        ),
        (T, T, T, T),
    ),
    "category_wrong": Spec(
        BASE, BASE_TOTAL, read([L1, L2, with_(L3, category="veg")], BASE_TOTAL), (T, T, F, T)
    ),
    "boundary_ten": Spec(TEN, TEN_TOTAL, read(TEN_BOUNDARY, TEN_TOTAL), (T, T, T, T)),
    "below_ten": Spec(TEN, TEN_TOTAL, read(TEN_BELOW, TEN_TOTAL), (F, T, F, T)),
    # Pairing is one to one: two expected lines with one name, one read -> 1 pair for them.
    "dup_names": Spec([DUP, DUP, L2], 1000.0, read([DUP, L2], 1000.0), (F, T, F, T)),
    "not_bill": Spec(BASE, BASE_TOTAL, NOT_BILL, (F, F, F, T)),
    "unreadable": Spec(BASE, BASE_TOTAL, "notjson", (F, F, F, T)),
    "refused": Spec(BASE, BASE_TOTAL, "refusal", (F, F, F, T)),
    "order_webp": Spec(
        BASE,
        BASE_TOTAL,
        read(BASE, BASE_TOTAL),
        (T, T, T, T),
        media_type="image/webp",
        kind="order",
    ),
    "jpeg_exact": Spec(
        BASE, BASE_TOTAL, read(BASE, BASE_TOTAL), (T, T, T, T), media_type="image/jpeg"
    ),
    # Held out (16.1): scored only with --held-out.
    "h_exact": Spec(BASE, BASE_TOTAL, read(BASE, BASE_TOTAL), (T, T, T, T), held_out=True),
    "h_missing": Spec(BASE, BASE_TOTAL, read([L1, L2], BASE_TOTAL), (F, T, F, T), held_out=True),
}
EXT = {"image/png": "png", "image/jpeg": "jpeg", "image/webp": "webp"}
PHOTO_RE = re.compile(rb"I5PHOTO:([A-Za-z0-9_]+);")


def photo_name(case_id: str, media_type: str = "image/png") -> str:
    return f"{PHOTO_MARKER}-{case_id}.{EXT[media_type]}"


def photo_bytes(case_id: str) -> bytes:
    return BILL_PNG.read_bytes() + b"I5PHOTO:" + case_id.encode() + b";"


def case_line(case_id: str, spec: Spec) -> dict[str, Any]:
    return {
        "id": case_id,
        "held_out": spec.held_out,
        "photo": photo_name(case_id, spec.media_type),
        "media_type": spec.media_type,
        "kind": spec.kind,
        "expected": {"total": spec.expected_total, "lines": [dict(x) for x in spec.expected_lines]},
    }


# ---------------------------------------------------------------------------------------------
# Fake model client (tech-design 7.1)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def image_blocks(request: dict[str, Any]) -> list[Any]:
    out = []
    for msg in request.get("messages") or []:
        content = _get(msg, "content")
        if isinstance(content, list):
            out += [b for b in content if _get(b, "type") == "image"]
    return out


def photo_id(request: dict[str, Any]) -> str | None:
    for block in image_blocks(request):
        data = _get(_get(block, "source"), "data")
        if isinstance(data, str):
            match = PHOTO_RE.search(b64decode(data))
            if match:
                return match.group(1).decode()
    return None


def schema_of(request: dict[str, Any]) -> Any:
    config = request.get("output_config") or {}
    fmt = _get(config, "format")
    if fmt is None:
        fmt = request.get("output_format")
    return _get(fmt, "schema") if fmt is not None else None


def _message(blocks: list[Any], stop_reason: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="msg_fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5-5",
        content=blocks,
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=SimpleNamespace(
            input_tokens=COUNTED,
            output_tokens=500,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


@dataclass
class FakeMessages:
    created: list[dict[str, Any]] = field(default_factory=list)
    counted: list[dict[str, Any]] = field(default_factory=list)

    def count_tokens(self, **request: Any) -> SimpleNamespace:
        self.counted.append(request)
        return SimpleNamespace(input_tokens=COUNTED)

    def create(self, **request: Any) -> SimpleNamespace:
        self.created.append(request)
        case_id = photo_id(request)
        assert case_id in CASES, "I5 test: the fake model got a request with no case photo"
        answer = CASES[case_id].answer
        if answer == "refusal":
            return _message([SimpleNamespace(type="text", text=OUTPUT_MARKER)], "refusal")
        if answer == "notjson":
            text = f"{OUTPUT_MARKER} this is not the schema"
            return _message([SimpleNamespace(type="text", text=text)], "end_turn")
        return _message([SimpleNamespace(type="text", text=json.dumps(answer))], "end_turn")

    def sent_ids(self) -> list[str | None]:
        return [photo_id(r) for r in self.created]


class FakeClient:
    def __init__(self) -> None:
        self.messages = FakeMessages()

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


@dataclass
class E2:
    run: ModuleType
    sets_dir: Path
    out_dir: Path
    db_path: Path
    capsys: pytest.CaptureFixture[str]

    @property
    def bills_dir(self) -> Path:
        return self.sets_dir / "bills"

    def write_set(self, lines: list[dict[str, Any]], photos: bool = True) -> None:
        self.bills_dir.mkdir(parents=True, exist_ok=True)
        if photos:
            for line in lines:
                photo = line.get("photo")
                if isinstance(photo, str) and "/" not in photo and not Path(photo).is_absolute():
                    (self.bills_dir / photo).write_bytes(photo_bytes(line["id"]))
        text = "\n".join(json.dumps(x) for x in [*lines, {"complete": True}]) + "\n"
        (self.sets_dir / SET_FILE).write_text(text, encoding="utf-8")

    def write_cases(self, ids: list[str]) -> None:
        self.write_set([case_line(i, CASES[i]) for i in ids])

    def argv(self, *extra: str) -> list[str]:
        return [
            "--step",
            STEP,
            "--sets-dir",
            str(self.sets_dir),
            "--out",
            str(self.out_dir),
            "--db",
            str(self.db_path),
            *extra,
        ]

    def main(self, argv: list[str], client: FakeClient) -> Outcome:
        self.capsys.readouterr()
        try:
            code = self.run.main(argv, client=client, now=Clock(FIXED_NOW))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
        captured = self.capsys.readouterr()
        return Outcome(code, captured.out, captured.err)

    def reports(self) -> list[Path]:
        return sorted(self.out_dir.glob("*.json")) if self.out_dir.exists() else []

    def only_report(self) -> tuple[str, dict[str, Any]]:
        reports = self.reports()
        assert len(reports) == 1, f"I5: expected one report file, found {len(reports)}"
        text = reports[0].read_text(encoding="utf-8")
        return text, json.loads(text)

    def llm_rows(self) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if "llm_calls" not in names:
                return []
            return [dict(r) for r in conn.execute("SELECT * FROM llm_calls ORDER BY id")]


def _load_runner() -> ModuleType:
    if not RUN_PY.exists():
        pytest.fail("I5: evals/run.py does not exist (E0)")
    name = f"ladle_e2_run_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, RUN_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def e2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[E2]:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "LADLE_TEST_ANTHROPIC_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LADLE_EVALS_DIR", raising=False)
    monkeypatch.chdir(REPO)  # 16.7: run from the repo root
    run = _load_runner()
    out_dir = tmp_path / "out"
    try:
        yield E2(
            run=run,
            sets_dir=tmp_path / "sets",
            out_dir=out_dir,
            db_path=out_dir / "evals.db",
            capsys=capsys,
        )
    finally:
        sys.modules.pop(run.__name__, None)


def _assert_no_case_text(where: str, text: str) -> None:
    low = text.lower()
    for marker in (PHOTO_MARKER, NAME_MARKER, "emberleaf", "quillgrain", "mossbean"):
        assert marker not in low, f"I5: {where} carries case text ({marker})"
    assert OUTPUT_MARKER.lower() not in low, f"I5: {where} carries model output"


def _verdicts(ids: list[str]) -> dict[str, set[str]]:
    """Expected failing case ids per metric, from the 16.7 rules worked out per case above."""
    return {m: {i for i in ids if not CASES[i].verdict[k]} for k, m in enumerate(METRICS)}


# ---------------------------------------------------------------------------------------------
# I5: the step as 16.7 names it


def test_I5_bill_extraction_step_is_registered_as_the_contract_names_it(e2: E2) -> None:
    step = e2.run.STEPS.get(STEP)
    assert step is not None, "I5: evals/run.py STEPS has no bill_extraction step (16.7)"
    assert step.name == STEP
    assert step.purpose == "extraction", "I5: the step must use the prod extraction purpose"
    assert step.prompt == "extract_bill", "I5: the step must use the prod prompt extract_bill"
    assert step.set_file == SET_FILE
    assert tuple(step.metrics) == METRICS, (
        "I5: metrics must be named after his bars (bars.yaml bill_extraction)"
    )
    assert callable(getattr(step, "check_case", None)), "I5: the step needs check_case (16.7)"
    case = e2.run.Case(id="c1", held_out=False, data={}, sets_dir=e2.sets_dir)
    assert case.sets_dir == e2.sets_dir, "I5: Case gains sets_dir (16.7)"
    assert e2.run.Case(id="c1", held_out=False, data={}).sets_dir is None


# ---------------------------------------------------------------------------------------------
# I5: scoring by the 16.7 rules, through the real runner with a fake model


TUNING = [i for i, s in CASES.items() if not s.held_out]
HELD = [i for i, s in CASES.items() if s.held_out]
INTERLEAVED = TUNING[:3] + HELD[:1] + TUNING[3:9] + HELD[1:] + TUNING[9:]


def test_I5_each_photo_is_scored_by_the_contract_rules(e2: E2) -> None:
    e2.write_cases(INTERLEAVED)
    client = FakeClient()
    outcome = e2.main(e2.argv(), client)
    assert outcome.code == 0, f"I5: a complete run must exit 0, got {outcome.code}\n{outcome.err}"
    text, report = e2.only_report()

    assert report["step"] == STEP and report["purpose"] == "extraction"
    assert report["prompt"]["name"] == "extract_bill"
    assert report["cap_usd"] == pytest.approx(CAPS_YAML_CAP)
    assert report["errors"] == {}, (
        f"I5: not_bill, unreadable and refused photos are scored, not errors: {report['errors']}"
    )
    assert report["stopped"] is None and report["not_run_case_ids"] == []
    assert report["case_ids"] == TUNING, "I5: held-out photos must not run without --held-out"
    assert report["held_out_included"] is False
    assert report["set"]["cases"] == len(CASES) and report["set"]["held_out"] == len(HELD)

    # One extraction call per tuning photo, through llm.py with the prod purpose and prompt.
    assert client.messages.sent_ids() == TUNING, "I5: one call per photo, in set order"
    for held in HELD:
        assert held not in client.messages.sent_ids(), "I5: a held-out photo reached the model"
    rows = e2.llm_rows()
    assert len(rows) == len(TUNING)
    assert {(r["purpose"], r["prompt_name"]) for r in rows} == {("extraction", "extract_bill")}

    expected = _verdicts(TUNING)
    wrong: list[str] = []
    for metric in METRICS:
        got = set(report["failed_case_ids"].get(metric, []))
        if got != expected[metric]:
            wrong.append(
                f"{metric}: should fail {sorted(expected[metric])}, failed {sorted(got)}"
                f" (wrongly failed {sorted(got - expected[metric])},"
                f" wrongly passed {sorted(expected[metric] - got)})"
            )
        scores = report["scores"][metric]
        assert set(scores) == {"all"}, "I5: without --held-out the only slice is `all`"
        assert scores["all"]["total"] == len(TUNING)
        assert scores["all"]["passed"] == len(TUNING) - len(expected[metric])
    assert not wrong, "I5: scoring differs from tech-design 16.7:\n" + "\n".join(wrong)

    _assert_no_case_text("the report", text)
    _assert_no_case_text("stdout", outcome.out)
    _assert_no_case_text("stderr", outcome.err)
    for metric in METRICS:
        assert re.search(rf"^{metric} all \d+/\d+$", outcome.out, re.M), (
            f"I5: stdout has no `{metric} all passed/total` line"
        )


def test_I5_held_out_slice_is_scored_only_with_held_out(e2: E2) -> None:
    e2.write_cases(INTERLEAVED)
    client = FakeClient()
    outcome = e2.main(e2.argv("--held-out"), client)
    assert outcome.code == 0, f"I5: --held-out run must exit 0, got {outcome.code}\n{outcome.err}"
    _text, report = e2.only_report()

    assert report["held_out_included"] is True
    assert report["case_ids"] == INTERLEAVED
    assert sorted(i for i in client.messages.sent_ids() if i in HELD) == sorted(HELD)

    tuning_fail = _verdicts(TUNING)
    held_fail = _verdicts(HELD)
    for metric in METRICS:
        scores = report["scores"][metric]
        assert set(scores) == {"all", "tuning", "held_out"}, (
            f"I5: {metric} must have all, tuning and held_out slices with --held-out"
        )
        held = scores["held_out"]
        assert (held["passed"], held["total"]) == (len(HELD) - len(held_fail[metric]), len(HELD))
        tuning = scores["tuning"]
        assert (tuning["passed"], tuning["total"]) == (
            len(TUNING) - len(tuning_fail[metric]),
            len(TUNING),
        )
        assert scores["all"]["total"] == len(CASES)
        assert set(report["failed_case_ids"].get(metric, [])) == (
            tuning_fail[metric] | held_fail[metric]
        )


# ---------------------------------------------------------------------------------------------
# I5: the eval sends the exact prod request (6.7), so it scores what prod does


def test_I5_eval_sends_the_same_request_as_prod_extraction(e2: E2) -> None:
    ids = ["exact", "order_webp", "jpeg_exact"]
    e2.write_cases(ids)
    client = FakeClient()
    outcome = e2.main(e2.argv(), client)
    assert outcome.code == 0, outcome.err
    eval_requests = {photo_id(r): r for r in client.messages.created}
    assert set(eval_requests) == set(ids)

    from app import extract
    from app.llm import LLM

    prod_client = FakeClient()
    llm = LLM(e2.db_path, prod_client, now=Clock(FIXED_NOW))
    run_id = llm.start_run("test", cap_usd=1.0)
    for case_id in ids:
        media_type = CASES[case_id].media_type
        image = (e2.bills_dir / photo_name(case_id, media_type)).read_bytes()
        got = extract.extract_bill(llm, run_id, image, media_type)
        assert got.kind == "bill", f"I5 setup: prod extraction read {case_id} as {got.kind}"
        prod = prod_client.messages.created[-1]
        ours = eval_requests[case_id]

        (block,) = image_blocks(ours)
        assert _get(_get(block, "source"), "media_type") == media_type, (
            "I5: the eval must send the photo with the case's media_type"
        )
        for key in ("messages", "system", "model", "max_tokens"):
            assert ours.get(key) == prod.get(key), (
                f"I5: the eval's `{key}` differs from prod extract.extract_bill ({case_id})"
            )
        assert schema_of(ours) is not None, "I5: the eval must use extract.OUTPUT_FORMAT"
        assert schema_of(ours) == schema_of(prod), "I5: the eval's output schema is not prod's"
        assert not ours.get("tools") and ours.get("tool_choice") is None, (
            "I5: the extraction request has no tools (6.7)"
        )


# ---------------------------------------------------------------------------------------------
# I5: check_case refuses a malformed case before anything is sent


def _bad(**over: Any) -> dict[str, Any]:
    line = case_line("bad", CASES["exact"])
    line["photo"] = photo_name("bad")
    for key, value in over.items():
        if key == "expected_total":
            line["expected"]["total"] = value
        elif key == "expected_lines":
            line["expected"]["lines"] = value
        elif value is ...:
            line.pop(key)
        else:
            line[key] = value
    return line


BAD_CASES = {
    "dotdot": _bad(photo=f"../{PHOTO_MARKER}-up.png"),
    "dotdot_inside": _bad(photo=f"x/../{PHOTO_MARKER}-bad.png"),
    "absolute": _bad(photo="ABSOLUTE"),
    "missing_file": _bad(photo=f"{PHOTO_MARKER}-nowhere.png"),
    "too_big": _bad(photo=f"{PHOTO_MARKER}-big.png"),
    "no_photo": _bad(photo=...),
    "media_type_gif": _bad(media_type="image/gif"),
    "no_media_type": _bad(media_type=...),
    "kind_receipt": _bad(kind="receipt"),
    "no_expected": _bad(expected=...),
    "no_lines": _bad(expected_lines=[]),
    "total_string": _bad(expected_total="1234.5"),
    "price_null": _bad(expected_lines=[with_(L1, price=None), L2, L3]),
    "qty_string": _bad(expected_lines=[with_(L1, qty="2"), L2, L3]),
    "no_category": _bad(expected_lines=[{k: v for k, v in L1.items() if k != "category"}]),
    "no_raw_name": _bad(expected_lines=[{k: v for k, v in L1.items() if k != "raw_name"}]),
    "held_out_bad": _bad(held_out=True, kind="receipt"),
}


def _write_refused_set(e2: E2, bad: dict[str, Any]) -> None:
    bad = json.loads(json.dumps(bad))
    if bad.get("photo") == "ABSOLUTE":
        bad["photo"] = str(e2.bills_dir / f"{PHOTO_MARKER}-abs.png")
    e2.bills_dir.mkdir(parents=True, exist_ok=True)
    # Files that exist, so only the rule under test can refuse them.
    (e2.sets_dir / f"{PHOTO_MARKER}-up.png").write_bytes(photo_bytes("bad"))
    (e2.bills_dir / f"{PHOTO_MARKER}-bad.png").write_bytes(photo_bytes("bad"))
    (e2.bills_dir / f"{PHOTO_MARKER}-abs.png").write_bytes(photo_bytes("bad"))
    (e2.bills_dir / f"{PHOTO_MARKER}-big.png").write_bytes(b"\0" * (MAX_PHOTO_BYTES + 1))
    good1 = case_line("exact", CASES["exact"])
    good3 = case_line("missing", CASES["missing"])
    e2.write_set([good1, good3])  # writes the good photos
    lines = [good1, bad, good3]
    text = "\n".join(json.dumps(x) for x in [*lines, {"complete": True}]) + "\n"
    (e2.sets_dir / SET_FILE).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("check", [False, True], ids=["run", "check"])
@pytest.mark.parametrize("which", list(BAD_CASES))
def test_I5_malformed_case_is_refused_before_anything_is_sent(
    e2: E2, which: str, check: bool
) -> None:
    _write_refused_set(e2, BAD_CASES[which])
    client = FakeClient()
    outcome = e2.main(e2.argv(*(["--check"] if check else [])), client)

    what = f"I5 ({which})"
    assert outcome.code == 2, f"{what}: expected exit 2 (refused), got {outcome.code}"
    reason = outcome.err.strip()
    assert len(reason.splitlines()) == 1, f"{what}: the reason must be one line:\n{reason}"
    assert "case 2:" in reason, f"{what}: the reason must name `case 2:` (16.7): {reason!r}"
    assert not client.touched, f"{what}: the model client was used before the refusal"
    assert e2.reports() == [], f"{what}: a report was written for a refused run"
    assert e2.llm_rows() == [], f"{what}: an llm_calls row was written for a refused run"
    assert "cases " not in outcome.out, f"{what}: --check printed counts for a refused set"
    _assert_no_case_text("stderr", outcome.err)
    _assert_no_case_text("stdout", outcome.out)


def test_I5_check_passes_a_valid_set_with_a_photo_at_the_size_limit(e2: E2) -> None:
    e2.write_cases(["exact", "h_exact", "order_webp"])
    limit = e2.bills_dir / photo_name("exact")
    data = photo_bytes("exact")
    limit.write_bytes(data + b"\0" * (MAX_PHOTO_BYTES - len(data)))
    assert limit.stat().st_size == MAX_PHOTO_BYTES

    client = FakeClient()
    outcome = e2.main(e2.argv("--check"), client)
    assert outcome.code == 0, (
        f"I5: a valid set must pass --check, got {outcome.code}\n{outcome.err}"
    )
    assert "cases 3, held out 1" in outcome.out, outcome.out
    assert not client.touched and e2.reports() == []
    _assert_no_case_text("stdout", outcome.out)
