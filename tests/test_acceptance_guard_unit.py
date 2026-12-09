"""Unit tests for harness/acceptance_guard.py beyond the H1 acceptance tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[1] / "harness" / "acceptance_guard.py"


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, message: str) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"{message}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _guard(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(GUARD), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, "README.md", "base")
    return tmp_path


def test_unreadable_base_fails_closed(repo: Path) -> None:
    result = _guard(repo, "--base", "no-such-ref", "--head", "HEAD")
    assert result.returncode == 2
    assert "cannot read" in result.stderr


def test_test_author_commit_outside_acceptance_warns_but_passes(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "acceptance").mkdir()
    (repo / "acceptance" / "test_x.py").write_text("x = 1\n")
    (repo / "app.py").write_text("y = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tests\n\nLadle-Role: test-author")
    result = _guard(repo, "--base", base, "--head", "HEAD")
    assert result.returncode == 0
    assert "WARNING" in result.stdout
    assert "app.py" in result.stdout


def test_merge_bringing_in_protected_change_is_not_blamed(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "app/x.py", "feature work")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "acceptance/test_a.py", "tests\n\nLadle-Role: test-author")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-edit", "main")
    result = _guard(repo, "--base", base, "--head", "HEAD")
    assert result.returncode == 0, result.stdout


def test_evil_merge_editing_acceptance_fails(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "app/x.py", "feature work")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "acceptance/test_a.py", "tests\n\nLadle-Role: test-author")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-commit", "main")
    (repo / "acceptance" / "test_a.py").write_text("weakened\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-edit")
    merge = _git(repo, "rev-parse", "HEAD")
    result = _guard(repo, "--base", base, "--head", "HEAD")
    assert result.returncode == 1
    assert merge[:7] in result.stdout
    assert "acceptance/test_a.py" in result.stdout


def test_merge_ours_reverting_acceptance_change_fails(repo: Path) -> None:
    _commit(repo, "acceptance/test_a.py", "tests v1\n\nLadle-Role: test-author")
    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "app/x.py", "feature work")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "acceptance/test_a.py", "tests v2\n\nLadle-Role: test-author")
    main_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "-s", "ours", "--no-edit", "main")
    result = _guard(repo, "--base", main_tip, "--head", "HEAD")
    assert result.returncode == 1, result.stdout
    assert "acceptance/test_a.py" in result.stdout


def test_later_test_author_edit_is_the_one_that_counts(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "acceptance/test_a.py", "v1\n\nLadle-Role: test-author")
    _commit(repo, "acceptance/test_a.py", "v2\n\nLadle-Role: test-author")
    result = _guard(repo, "--base", base, "--head", "HEAD")
    assert result.returncode == 0, result.stdout
