"""Unit tests for harness/secret_scan.py (H8). Fake secrets are built from pieces."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "harness" / "secret_scan.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("secret_scan", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["secret_scan"] = module
    spec.loader.exec_module(module)
    return module


scan = _load()

ANTHROPIC = "sk-" + "ant-" + "api03-" + "x" * 40
TELEGRAM = "987654" + "321:" + "A" * 35


def test_line_numbers_across_hunks() -> None:
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,2 +1,2 @@\n ctx\n-old\n+new\n"
        "@@ -10,2 +10,3 @@\n ctx\n+ok\n" + f"+k = '{ANTHROPIC}'\n"
    )
    [finding] = scan.scan_diff(diff)
    assert (finding.path, finding.line, finding.kind) == ("a.py", 12, "anthropic api key")


def test_added_line_starting_with_plus_plus_plus_is_scanned() -> None:
    diff = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+++{TELEGRAM}\n"
    assert [f.kind for f in scan.scan_diff(diff)] == ["telegram bot token"]


@pytest.mark.parametrize(
    "line",
    [
        "at 12:30 and 19:45",
        "id 1234567890 only",
        "sk-ant-short",
        "url https://example.invalid/1234:abc",
        "FLY_API_TOKEN=${{ secrets.FLY_API_TOKEN }}",
    ],
)
def test_near_misses_pass(line: str) -> None:
    diff = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+{line}\n"
    assert scan.scan_diff(diff) == []


def test_finding_text_never_holds_value() -> None:
    diff = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+{ANTHROPIC}\n"
    [finding] = scan.scan_diff(diff)
    assert ANTHROPIC not in str(finding)
    assert "x" * 10 not in str(finding)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(repo), *args],  # noqa: S607 - git on PATH in CI
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_secret_added_then_removed_in_later_commit_is_caught(tmp_path: Path) -> None:
    """Per-commit `git log -p` output, as CI builds it, keeps a secret a later commit removed."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("hello\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text(f"hello\ntoken {TELEGRAM}\n")
    _git(repo, "commit", "-qam", "leak")
    leak = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text("hello\n")
    _git(repo, "commit", "-qam", "remove")

    net = _git(repo, "diff", f"{base}...HEAD")
    assert scan.scan_diff(net) == []

    log = _git(repo, "log", "-p", "--no-merges", "--format=commit %H", f"{base}..HEAD")
    [finding] = scan.scan_diff(log)
    assert (finding.path, finding.line, finding.commit) == ("a.txt", 2, leak)


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clean = tmp_path / "clean.diff"
    clean.write_text("diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+hi\n")
    dirty = tmp_path / "dirty.diff"
    dirty.write_text(f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+{TELEGRAM}\n")
    assert scan.main(["--diff", str(clean)]) == 0
    assert scan.main(["--diff", str(clean), "--diff", str(dirty)]) == 1
    assert "::error file=a,line=1::" in capsys.readouterr().out
    assert scan.main(["--diff", str(tmp_path / "missing.diff")]) == 2


@pytest.mark.parametrize(
    "line",
    [
        "url = 'https://api.telegram.org/bot" + TELEGRAM + "/sendMessage'",
        "path bot" + TELEGRAM,
        "path Bot" + TELEGRAM,
    ],
    ids=["bot-api-url", "bot-prefix", "Bot-prefix"],
)
def test_telegram_token_after_bot_prefix_is_caught(line: str) -> None:
    diff = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+{line}\n"
    assert [f.kind for f in scan.scan_diff(diff)] == ["telegram bot token"]


def test_each_diff_file_starts_without_a_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Net-diff findings must not inherit the last commit header of the per-commit log."""
    log = tmp_path / "commits.diff"
    log.write_text(
        "commit " + "a" * 40 + "\ndiff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -0,0 +1 @@\n+y=1\n"
    )
    net = tmp_path / "net.diff"
    net.write_text(f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1 @@\n+{TELEGRAM}\n")
    assert scan.main(["--diff", str(log), "--diff", str(net)]) == 1
    out = capsys.readouterr()
    assert "commit" not in out.out
    assert "1 possible" in out.err
