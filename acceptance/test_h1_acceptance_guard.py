"""H1 acceptance guard (GitHub issue #5, specs/issues.md H1).

Criterion H1: a fixture commit without `Ladle-Role: test-author` touching `acceptance/`
makes the job fail; with the trailer it passes; a commit not touching `acceptance/` passes.

Interface contract (given with the issue):
    python harness/acceptance_guard.py [--base REV] [--head REV]
run with the working directory inside the git repository to check. It checks every
commit in base..head; exit 0 when all pass, 1 when any commit touching `acceptance/`
lacks the trailer, naming each failing commit's SHA and the acceptance/ path(s).
`--head` defaults to HEAD, `--base` to origin/main. The `checks` job in
`.github/workflows/ci.yml` runs it on pull requests over base sha..head sha.

Every repository here is a throwaway one built in tmp_path with synthetic commits.
No network.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "harness" / "acceptance_guard.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

TRAILER = "Ladle-Role: test-author"


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture Author",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture Author",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
    )
    return env


class FixtureRepo:
    """A throwaway git repository with synthetic commits."""

    def __init__(self, path: Path, home: Path) -> None:
        self.path = path
        self.env = _env(home)
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        self.write("README.md", "fixture repo\n")
        self.base = self.commit("Initial commit")

    def git(self, *args: str) -> str:
        result = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def write(self, rel: str, content: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        self.git("add", "--", rel)

    def remove(self, rel: str) -> None:
        self.git("rm", "-q", "--", rel)

    def rename(self, old: str, new: str) -> None:
        (self.path / new).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", old, new)

    def commit(self, message: str) -> str:
        msg_file = self.path.parent / f"{self.path.name}-msg.txt"
        msg_file.write_text(message)
        self.git("commit", "-q", "--no-verify", "--allow-empty", "-F", str(msg_file))
        return self.git("rev-parse", "HEAD")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def guard(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, str(GUARD), *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def guard_range(self, base: str, head: str | None = None) -> subprocess.CompletedProcess[str]:
        return self.guard("--base", base, "--head", head or self.head())


@pytest.fixture
def repo(tmp_path: Path) -> FixtureRepo:
    home = tmp_path / "home"
    home.mkdir()
    return FixtureRepo(tmp_path / "repo", home)


def _with_trailer(subject: str) -> str:
    return f"{subject}\n\nSynthetic fixture commit.\n\n{TRAILER}\n"


def _without_trailer(subject: str) -> str:
    return f"{subject}\n\nSynthetic fixture commit.\n"


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def _assert_guard_exists() -> None:
    assert GUARD.is_file(), f"acceptance guard not built: {GUARD} does not exist"


def _assert_fails_naming(
    result: subprocess.CompletedProcess[str], sha: str, paths: list[str]
) -> None:
    _assert_guard_exists()
    out = _output(result)
    assert result.returncode == 1, f"expected exit 1, got {result.returncode}\n{out}"
    assert sha[:7] in out, f"failing commit {sha[:7]} not named in output:\n{out}"
    for p in paths:
        assert p in out, f"acceptance path {p} not named in output:\n{out}"


def _assert_passes(result: subprocess.CompletedProcess[str]) -> None:
    _assert_guard_exists()
    out = _output(result)
    assert result.returncode == 0, f"expected exit 0, got {result.returncode}\n{out}"


# --- H1: commit without the trailer touching acceptance/ -> fails ------------------


def test_H1_commit_adding_acceptance_file_without_trailer_fails(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    sha = repo.commit(_without_trailer("Add acceptance test"))
    _assert_fails_naming(repo.guard_range(repo.base), sha, ["acceptance/test_x.py"])


def test_H1_commit_modifying_acceptance_file_without_trailer_fails(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert False\n")
    base = repo.commit(_with_trailer("Add acceptance test"))
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    sha = repo.commit(_without_trailer("Weaken acceptance test"))
    _assert_fails_naming(repo.guard_range(base), sha, ["acceptance/test_x.py"])


def test_H1_commit_deleting_acceptance_file_without_trailer_fails(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert False\n")
    base = repo.commit(_with_trailer("Add acceptance test"))
    repo.remove("acceptance/test_x.py")
    sha = repo.commit(_without_trailer("Drop acceptance test"))
    _assert_fails_naming(repo.guard_range(base), sha, ["acceptance/test_x.py"])


def test_H1_commit_renaming_out_of_acceptance_without_trailer_fails(repo: FixtureRepo) -> None:
    body = "def test_x():\n    assert False\n" * 5
    repo.write("acceptance/test_x.py", body)
    base = repo.commit(_with_trailer("Add acceptance test"))
    repo.rename("acceptance/test_x.py", "tests/test_x.py")
    sha = repo.commit(_without_trailer("Move test out of acceptance"))
    _assert_fails_naming(repo.guard_range(base), sha, ["acceptance/test_x.py"])


def test_H1_commit_renaming_into_acceptance_without_trailer_fails(repo: FixtureRepo) -> None:
    body = "def test_y():\n    assert True\n" * 5
    repo.write("tests/test_y.py", body)
    base = repo.commit(_without_trailer("Add unit test"))
    repo.rename("tests/test_y.py", "acceptance/test_y.py")
    sha = repo.commit(_without_trailer("Move test into acceptance"))
    _assert_fails_naming(repo.guard_range(base), sha, ["acceptance/test_y.py"])


def test_H1_commit_touching_nested_acceptance_fixture_without_trailer_fails(
    repo: FixtureRepo,
) -> None:
    repo.write("acceptance/fixtures/case.json", '{"synthetic": true}\n')
    sha = repo.commit(_without_trailer("Add fixture"))
    _assert_fails_naming(repo.guard_range(repo.base), sha, ["acceptance/fixtures/case.json"])


def test_H1_trailer_with_wrong_role_fails(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    sha = repo.commit("Add acceptance test\n\nSynthetic fixture commit.\n\nLadle-Role: builder\n")
    _assert_fails_naming(repo.guard_range(repo.base), sha, ["acceptance/test_x.py"])


def test_H1_trailer_text_outside_trailer_block_fails(repo: FixtureRepo) -> None:
    # The phrase appears only in the body, followed by a further prose paragraph,
    # so `git interpret-trailers --parse` finds no such trailer.
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    message = (
        "Add acceptance test\n\n"
        f"{TRAILER}\n\n"
        "This paragraph is prose, so the line above is not in the trailer block.\n"
    )
    sha = repo.commit(message)
    parsed = repo.git("interpret-trailers", "--parse", str(repo.path.parent / "repo-msg.txt"))
    assert TRAILER not in parsed, "fixture message unexpectedly parses as a trailer"
    _assert_fails_naming(repo.guard_range(repo.base), sha, ["acceptance/test_x.py"])


def test_H1_trailer_in_subject_only_fails(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    sha = repo.commit(f"{TRAILER}\n")
    _assert_fails_naming(repo.guard_range(repo.base), sha, ["acceptance/test_x.py"])


def test_H1_mixed_range_names_only_the_failing_commit(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_good.py", "def test_good():\n    assert True\n")
    good = repo.commit(_with_trailer("Add good acceptance test"))
    repo.write("app/thing.py", "VALUE = 1\n")
    plain = repo.commit(_without_trailer("Add product code"))
    repo.write("acceptance/test_bad.py", "def test_bad():\n    assert True\n")
    bad = repo.commit(_without_trailer("Sneak in acceptance test"))
    repo.write("app/thing.py", "VALUE = 2\n")
    repo.commit(_without_trailer("More product code"))

    result = repo.guard_range(repo.base)
    _assert_fails_naming(result, bad, ["acceptance/test_bad.py"])
    out = _output(result)
    assert good[:7] not in out, f"passing commit {good[:7]} wrongly reported:\n{out}"
    assert plain[:7] not in out, f"non-acceptance commit {plain[:7]} wrongly reported:\n{out}"


def test_H1_every_failing_commit_is_named(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_a.py", "def test_a():\n    assert True\n")
    first = repo.commit(_without_trailer("First bad commit"))
    repo.write("acceptance/test_b.py", "def test_b():\n    assert True\n")
    second = repo.commit(_without_trailer("Second bad commit"))
    result = repo.guard_range(repo.base)
    _assert_fails_naming(result, first, ["acceptance/test_a.py"])
    _assert_fails_naming(result, second, ["acceptance/test_b.py"])


def test_H1_failing_commit_before_head_is_caught(repo: FixtureRepo) -> None:
    # A later trailer-carrying commit must not launder an earlier bad one.
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    bad = repo.commit(_without_trailer("Bad commit"))
    repo.write("acceptance/test_x.py", "def test_x():\n    assert 1 == 1\n")
    repo.commit(_with_trailer("Test author touch-up"))
    _assert_fails_naming(repo.guard_range(repo.base), bad, ["acceptance/test_x.py"])


# --- H1: with the trailer -> passes ----------------------------------------------


def test_H1_commit_adding_acceptance_file_with_trailer_passes(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    repo.commit(_with_trailer("Add acceptance test"))
    _assert_passes(repo.guard_range(repo.base))


def test_H1_trailer_among_other_trailers_passes(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    repo.commit(
        "Add acceptance test\n\nSynthetic fixture commit.\n\n"
        f"{TRAILER}\n"
        "Co-Authored-By: Fixture Bot <bot@example.invalid>\n"
    )
    _assert_passes(repo.guard_range(repo.base))


def test_H1_modify_delete_rename_with_trailer_pass(repo: FixtureRepo) -> None:
    body = "def test_x():\n    assert True\n" * 5
    repo.write("acceptance/test_x.py", body)
    repo.write("acceptance/test_y.py", "def test_y():\n    assert True\n")
    repo.commit(_with_trailer("Add acceptance tests"))
    repo.write("acceptance/test_y.py", "def test_y():\n    assert 1 == 1\n")
    repo.commit(_with_trailer("Modify acceptance test"))
    repo.remove("acceptance/test_y.py")
    repo.commit(_with_trailer("Delete acceptance test"))
    repo.rename("acceptance/test_x.py", "acceptance/test_z.py")
    repo.commit(_with_trailer("Rename acceptance test"))
    _assert_passes(repo.guard_range(repo.base))


# --- H1: a commit not touching acceptance/ -> passes ------------------------------


def test_H1_commit_not_touching_acceptance_passes(repo: FixtureRepo) -> None:
    repo.write("app/thing.py", "VALUE = 1\n")
    repo.commit(_without_trailer("Add product code"))
    repo.write("tests/test_thing.py", "def test_thing():\n    assert True\n")
    repo.commit(_without_trailer("Add unit test"))
    _assert_passes(repo.guard_range(repo.base))


def test_H1_lookalike_paths_outside_acceptance_pass(repo: FixtureRepo) -> None:
    repo.write("acceptance.md", "notes\n")
    repo.write("acceptance_notes/readme.md", "notes\n")
    repo.write("specs/acceptance-criteria.md", "notes\n")
    repo.commit(_without_trailer("Add lookalike paths"))
    _assert_passes(repo.guard_range(repo.base))


def test_H1_empty_range_passes(repo: FixtureRepo) -> None:
    _assert_passes(repo.guard_range(repo.base, repo.base))


def test_H1_range_excludes_base_commit(repo: FixtureRepo) -> None:
    # The base commit itself (already on main) is not re-checked.
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    base = repo.commit(_without_trailer("Old commit already on main"))
    repo.write("app/thing.py", "VALUE = 1\n")
    repo.commit(_without_trailer("New product code"))
    _assert_passes(repo.guard_range(base))


# --- H1: defaults (--base origin/main, --head HEAD) -------------------------------


def test_H1_defaults_check_origin_main_to_head(repo: FixtureRepo) -> None:
    repo.write("acceptance/test_old.py", "def test_old():\n    assert True\n")
    main_tip = repo.commit(_without_trailer("Old commit already on main"))
    repo.git("update-ref", "refs/remotes/origin/main", main_tip)
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("app/thing.py", "VALUE = 1\n")
    repo.commit(_without_trailer("Product code"))
    _assert_passes(repo.guard())

    repo.write("acceptance/test_new.py", "def test_new():\n    assert True\n")
    bad = repo.commit(_without_trailer("Bad commit on feature"))
    _assert_fails_naming(repo.guard(), bad, ["acceptance/test_new.py"])


def test_H1_head_option_limits_the_range(repo: FixtureRepo) -> None:
    repo.write("app/thing.py", "VALUE = 1\n")
    clean = repo.commit(_without_trailer("Product code"))
    repo.write("acceptance/test_x.py", "def test_x():\n    assert True\n")
    repo.commit(_without_trailer("Bad commit after the checked range"))
    _assert_passes(repo.guard("--base", repo.base, "--head", clean))


# --- H1: the CI job runs the guard on pull requests -------------------------------


def _checks_job_text() -> str:
    text = CI_WORKFLOW.read_text()
    match = re.search(r"^  checks:\n(?P<body>(?:^(?:    .*|\s*)\n?)*)", text, re.MULTILINE)
    assert match, "ci.yml has no `checks` job"
    return match.group("body")


def test_H1_ci_checks_job_runs_guard_over_pr_commits() -> None:
    body = _checks_job_text()
    guard_lines = [line for line in body.splitlines() if "harness/acceptance_guard.py" in line]
    assert guard_lines, "the `checks` job in ci.yml does not run harness/acceptance_guard.py"
    assert all("--base" in line and "--head" in line for line in guard_lines), (
        "guard is not run with explicit --base and --head"
    )
    assert "pull_request.base.sha" in body, "guard range does not start at the PR's base sha"
    assert "pull_request.head.sha" in body, "guard range does not end at the PR's head sha"
