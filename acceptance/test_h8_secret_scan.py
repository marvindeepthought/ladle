"""H8 Secret scan in CI (GitHub issue #7, specs/issues.md wave 1).

Acceptance: a fixture diff with a fake Anthropic key or Telegram token pattern makes
the job fail; a clean diff passes.

Interface contract (issue brief): `python harness/secret_scan.py --diff <unified-diff>`
scans only added lines; exits 1 when a secret is found, naming the file, the line number
and the pattern kind without echoing the value; exits 0 on a clean diff. CI runs it.

The repo is public, push protection is on and this scanner scans its own PR diff, so no
fake secret appears here as one literal: every value is assembled at runtime from pieces
and written to tmp_path. All bodies are obviously fake.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "harness" / "secret_scan.py"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


# Fake secrets, built from pieces so no full pattern exists in this file.
def fake_anthropic_key() -> str:
    return "sk-" + "ant-" + "api03-" + "FAKE" * 20 + "-" + "x" * 6 + "AA"


def fake_telegram_token() -> str:
    return "1234567" + "890" + ":" + "FAKE" * 8 + "xyz"  # 35 chars after the colon


def fake_private_key_block() -> str:
    dashes = "-" * 5
    begin = dashes + "BEGIN " + "RSA " + "PRIVATE" + " KEY" + dashes
    end = dashes + "END " + "RSA " + "PRIVATE" + " KEY" + dashes
    return "\n".join([begin, "FAKE" * 16, end])


def fake_fly_token() -> str:
    return "fo" + "1_" + "FAKE" * 10 + "xyz"


def fake_fly_macaroon() -> str:
    return "Fly" + "V1 " + "fm2_" + "FAKE" * 12


def added_file_diff(path: str, lines: list[str]) -> str:
    """Unified diff that adds a new file with the given lines (line numbers 1..n)."""
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}"
    )


def run_scan(tmp_path: Path, diff_text: str) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.is_file(), f"H8 not built: {SCRIPT.relative_to(REPO)} does not exist"
    diff_file = tmp_path / "pr.diff"
    diff_file.write_text(diff_text, encoding="utf-8")
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(SCRIPT), "--diff", str(diff_file)],
        capture_output=True,
        text=True,
        cwd=REPO,
        timeout=60,
        check=False,
    )


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


CLEAN_LINES = [
    "def lunch_slot(hour: int) -> str:",
    '    """Cook arrives at 12:30; dinner at 19:45."""',
    '    return "lunch" if hour < 15 else "dinner"',
    "",
    "KITCHEN_SECRET_ENV = 'KITCHEN_SECRET'  # name only, value lives in Fly secrets",
]


def test_h8_anthropic_key_fails(tmp_path: Path) -> None:
    secret = fake_anthropic_key()
    diff = added_file_diff(
        "app/config_example.py",
        ["import os", f'ANTHROPIC_API_KEY = "{secret}"', "MODEL = 'placeholder'"],
    )
    result = run_scan(tmp_path, diff)
    out = output(result)
    assert result.returncode == 1, out
    assert "app/config_example.py" in out
    assert re.search(r"\b2\b", out), "output must name line 2 of the new file"
    assert "anthropic" in out.lower(), "output must name the pattern kind"


def test_h8_telegram_token_fails(tmp_path: Path) -> None:
    secret = fake_telegram_token()
    diff = added_file_diff(
        "app/bot_settings.py",
        ["# bot settings", "", f"BOT_TOKEN = '{secret}'"],
    )
    result = run_scan(tmp_path, diff)
    out = output(result)
    assert result.returncode == 1, out
    assert "app/bot_settings.py" in out
    assert re.search(r"\b3\b", out), "output must name line 3 of the new file"
    assert "telegram" in out.lower(), "output must name the pattern kind"


def test_h8_clean_diff_passes(tmp_path: Path) -> None:
    result = run_scan(tmp_path, added_file_diff("app/slots.py", CLEAN_LINES))
    assert result.returncode == 0, output(result)


@pytest.mark.parametrize(
    "make_secret",
    [fake_anthropic_key, fake_telegram_token, fake_fly_token, fake_fly_macaroon],
    ids=["anthropic", "telegram", "fly-fo1", "fly-v1"],
)
def test_h8_output_never_echoes_secret(tmp_path: Path, make_secret: Callable[[], str]) -> None:
    secret = make_secret()
    diff = added_file_diff("notes/leak.txt", ["before", f"token={secret}", "after"])
    result = run_scan(tmp_path, diff)
    out = output(result)
    assert result.returncode == 1, out
    assert secret not in out
    # Not even a long recognisable chunk of the value.
    assert "FAKE" * 4 not in out


def test_h8_private_key_block_fails(tmp_path: Path) -> None:
    lines = ["# deploy key", *fake_private_key_block().split("\n")]
    result = run_scan(tmp_path, added_file_diff("ops/id_rsa", lines))
    out = output(result)
    assert result.returncode == 1, out
    assert "ops/id_rsa" in out
    assert "FAKE" * 4 not in out


@pytest.mark.parametrize("make_token", [fake_fly_token, fake_fly_macaroon], ids=["fo1", "v1"])
def test_h8_fly_token_fails(tmp_path: Path, make_token: Callable[[], str]) -> None:
    diff = added_file_diff("ops/deploy.env", [f"FLY_API_TOKEN={make_token()}"])
    result = run_scan(tmp_path, diff)
    out = output(result)
    assert result.returncode == 1, out
    assert "ops/deploy.env" in out
    assert "fly" in out.lower(), "output must name the pattern kind"


def test_h8_removed_and_context_lines_not_flagged(tmp_path: Path) -> None:
    """Only added lines are scanned: removing a leaked key must not fail the job."""
    diff = (
        "diff --git a/app/config_example.py b/app/config_example.py\n"
        "index 2222222..3333333 100644\n"
        "--- a/app/config_example.py\n"
        "+++ b/app/config_example.py\n"
        "@@ -1,3 +1,3 @@\n"
        f" BOT_TOKEN_OLD = '{fake_telegram_token()}'\n"
        f'-ANTHROPIC_API_KEY = "{fake_anthropic_key()}"\n'
        '+ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]\n'
        " MODEL = 'placeholder'\n"
    )
    result = run_scan(tmp_path, diff)
    assert result.returncode == 0, output(result)


def test_h8_secret_in_second_file_of_multi_file_diff(tmp_path: Path) -> None:
    diff = added_file_diff("app/slots.py", CLEAN_LINES) + added_file_diff(
        "app/bot_settings.py", ["x = 1", f"BOT_TOKEN = '{fake_telegram_token()}'"]
    )
    result = run_scan(tmp_path, diff)
    out = output(result)
    assert result.returncode == 1, out
    assert "app/bot_settings.py" in out


def test_h8_ci_job_runs_secret_scan() -> None:
    """The scan is a step of the CI workflow, so a flagged diff fails the job."""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "harness/secret_scan.py" in text, "ci.yml has no secret scan step"
    assert "--diff" in text, "ci.yml must pass the PR diff to the scanner"
