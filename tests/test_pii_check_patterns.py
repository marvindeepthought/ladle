"""Unit tests for harness/pii_check.py patterns (H9). Values are synthetic and built at
runtime so this file never trips the check it tests."""

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "harness" / "pii_check.py"
_spec = importlib.util.spec_from_file_location("pii_check", _PATH)
assert _spec and _spec.loader
pii_check = importlib.util.module_from_spec(_spec)
sys.modules["pii_check"] = pii_check
_spec.loader.exec_module(pii_check)


@pytest.mark.parametrize(
    "text",
    [
        "uses: actions/checkout@v4",
        "ruff==0.17.6 mypy==2.4.1",
        "date 2026-12-09, at 13:00",
        "LOCKED = " + "2026" + "1209",
        "x = a + 1",
        "sha 00aff40",
        "price Rs 1,250.50",
        "decorator @pytest.mark.parametrize",
    ],
)
def test_clean_lines_have_no_findings(text: str) -> None:
    assert pii_check.scan_text(text) == []


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("ref " + "4321" + "98765", "long-number"),
        ("call " + "98765" + " " + "43210", "phone"),
        ("call " + "0" + "98765" + "-" + "43210", "phone"),
        ("call " + "+44 " + "20 " + "7946 " + "0000", "phone"),
        ("mail a.b" + "@" + "example" + ".org", "email"),
    ],
)
def test_personal_data_found(text: str, category: str) -> None:
    assert category in pii_check.scan_text(text)


def test_finding_never_echoes_value() -> None:
    rendered = pii_check.Finding("app/x.py", "email", 3).render()
    assert rendered == "app/x.py:3: email"
