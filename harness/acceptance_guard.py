"""Acceptance guard (issue H1).

Fails when a commit in base..head touches `acceptance/` without the git trailer
`Ladle-Role: test-author`. Only the test author writes acceptance tests
(specs/agent-loop.md, "Protected tests").

Usage: python harness/acceptance_guard.py [--base REV] [--head REV]
Run from inside the git repository to check. Exit codes: 0 pass, 1 a commit
fails the rule, 2 the range could not be read (fails closed).

Warnings (exit code unchanged) go to the reviewer, who judges them: a
test-author commit that also touches files outside `acceptance/`.
"""

from __future__ import annotations

import argparse
import subprocess  # noqa: S404  # only fixed git argv, never a shell
import sys
from dataclasses import dataclass

PROTECTED = "acceptance/"
TRAILER_KEY = "Ladle-Role"
TRAILER_VALUE = "test-author"


class GitError(Exception):
    pass


def git(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    paths: tuple[str, ...]
    has_trailer: bool

    @property
    def protected_paths(self) -> list[str]:
        return [p for p in self.paths if p.startswith(PROTECTED)]

    @property
    def other_paths(self) -> list[str]:
        return [p for p in self.paths if not p.startswith(PROTECTED)]


def commits_in_range(base: str, head: str) -> list[str]:
    base_sha = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    head_sha = git("rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}").strip()
    out = git("rev-list", "--reverse", f"{base_sha}..{head_sha}")
    return out.split()


def changed_paths(sha: str) -> tuple[str, ...]:
    """Every path a commit adds, modifies or deletes; both sides of a rename.

    Renames are split into delete plus add, so both sides are listed. A merge
    commit lists only paths that differ from every parent (`--cc`), that is
    conflict resolutions and changes made in the merge itself; files brought
    in unchanged from a parent are checked on their own commits.
    """
    parents = git("rev-list", "--parents", "-n", "1", sha).split()[1:]
    if len(parents) > 1:
        out = git("diff-tree", "-z", "--no-commit-id", "--name-only", "--cc", sha)
    else:
        out = git("diff-tree", "-z", "-r", "--root", "--no-commit-id", "--no-renames",
                  "--name-only", sha)  # fmt: skip
    return tuple(sorted({p for p in out.split("\0") if p}))


def has_test_author_trailer(sha: str) -> bool:
    fmt = f"%(trailers:key={TRAILER_KEY},valueonly,unfold,separator=%x00)"
    values = git("log", "-1", f"--format={fmt}", sha).split("\0")
    return any(v.strip() == TRAILER_VALUE for v in values)


def load_commit(sha: str) -> Commit:
    subject = git("log", "-1", "--format=%s", sha).strip()
    return Commit(sha, subject, changed_paths(sha), has_test_author_trailer(sha))


def check(base: str, head: str) -> tuple[list[Commit], list[Commit], int]:
    """Return (failures, warnings, number of commits checked)."""
    commits = [load_commit(sha) for sha in commits_in_range(base, head)]
    failures = [c for c in commits if c.protected_paths and not c.has_trailer]
    warnings = [c for c in commits if c.has_trailer and c.other_paths]
    return failures, warnings, len(commits)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--base", default="origin/main", help="exclusive start")
    parser.add_argument("--head", default="HEAD", help="inclusive end")
    args = parser.parse_args(argv)

    try:
        failures, warnings, count = check(args.base, args.head)
    except GitError as exc:
        print(f"acceptance guard: cannot read {args.base}..{args.head}: {exc}", file=sys.stderr)
        return 2

    for c in warnings:
        print(
            f"WARNING {c.sha[:12]} ({c.subject}): has {TRAILER_KEY}: {TRAILER_VALUE} but also "
            f"touches files outside {PROTECTED}: {', '.join(c.other_paths)}"
        )
    for c in failures:
        print(
            f"FAIL {c.sha[:12]} ({c.subject}): touches {PROTECTED} without trailer "
            f"'{TRAILER_KEY}: {TRAILER_VALUE}': {', '.join(c.protected_paths)}"
        )
    if failures:
        print(f"acceptance guard: {len(failures)} of {count} commit(s) failed")
        return 1
    print(f"acceptance guard: {count} commit(s) checked, all pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
