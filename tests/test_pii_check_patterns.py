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
        ("call " + "9876" + "-12-" + "3456", "phone"),
        ("call +91 " + "9876" + "-12-" + "3456", "phone"),
        ("id " + "12345678" + "-12-" + "09", "long-number"),
        ("ref " + "1234567" + "2026-12-09", "long-number"),
    ],
)
def test_personal_data_found(text: str, category: str) -> None:
    assert category in pii_check.scan_text(text)


def test_finding_never_echoes_value() -> None:
    rendered = pii_check.Finding("app/x.py", "email", 3).render()
    assert rendered == "app/x.py:3: email"


@pytest.mark.parametrize(
    "text",
    [
        "pin " + "a" * 7 + "1234" + "56789" + "b" * 29,  # 40-char hex with a 9-digit run
        "sha256:" + "f" * 20 + "1234" + "56789" + "e" * 35,  # 64-char hex
    ],
)
def test_hex_hashes_are_not_long_numbers(text: str) -> None:
    assert pii_check.scan_text(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "acct " + "1234 " + "5678 " + "9012",
        "card " + "4111-" + "1111-" + "1111-" + "1111",
        "landline " + "080 " + "2345 " + "6789",
    ],
)
def test_grouped_numbers_are_long_numbers(text: str) -> None:
    assert "long-number" in pii_check.scan_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "range 10-20-30 and 2026-12-09",
        "at 2026-12-09 18:00:00",
        "at 2026-12-09T18:00:00.123456+05:30",
        "sizes 100 200 300 400",
        "[10 20 30 40 50]",
        "id 123e4567-e89b-12d3-a456-" + "4266" + "1417" + "4000",
    ],
)
def test_dates_lists_and_uuids_pass(text: str) -> None:
    assert pii_check.scan_text(text) == []


def test_hex_blanking_does_not_hide_email() -> None:
    assert "email" in pii_check.scan_text("a" * 32 + "@" + "example" + ".org")


def test_added_line_starting_with_plus_plus_is_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diff = (
        "diff --git a/x.patch b/x.patch\n--- /dev/null\n+++ b/x.patch\n@@ -0,0 +1,2 @@\n"
        "+++ mail a" + "@" + "example" + ".org\n+clean\n"
    ).encode()
    monkeypatch.setattr(pii_check, "git", lambda *args: diff)
    lines = pii_check.added_lines("b", "h", "x.patch")
    assert lines[0][0] == 1 and "email" in pii_check.scan_text(lines[0][1])
    assert len(lines) == 2
