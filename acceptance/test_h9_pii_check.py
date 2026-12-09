"""H9 Personal-data check: acceptance tests.

Criterion (specs/issues.md, H9): a PR adding any image, a 9+ digit number, a phone
number, an email, or a file under `evals/` other than run.py, bars.yaml, caps.yaml
fails; a fixture explicitly marked synthetic in `acceptance/fixtures/SYNTHETIC` passes.

Interface contract (given for issue #8):
- `python harness/pii_check.py --base <ref> --head <ref>`, run with cwd at a git repo
  root, checks only what base...head adds (added lines, added or changed files).
- Exit 0 = pass, exit 1 = fail; on failure, one stdout line per finding naming the file
  path and the category: image, long-number, phone, email, evals-file.
- `acceptance/fixtures/SYNTHETIC` at head lists exempt repo-relative paths, one per
  line; blank lines and `#` comments are ignored. Listed files are exempt from all
  categories.
- CI runs it on every PR.

This file runs inside the check's own PR, so it holds no literal phone number, email,
long number or image: each is built at runtime and written into a throwaway repo.
"""

from __future__ import annotations

import os
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "harness" / "pii_check.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

# --- synthetic values, assembled at runtime -------------------------------------------

# Nine contiguous digits: the smallest number the check must reject.
LONG_NUMBER = "1234" + "56789"
# Eight contiguous digits (a date-like value): below the 9+ threshold.
SHORT_NUMBER = "2026" + "1209"
# Indian mobile in a spaced form, so no run of 9+ contiguous digits: tests phone
# detection on its own, not the long-number rule.
PHONE = "+91 " + "98765" + " " + "43210"
EMAIL = "cook.synthetic" + "@" + "mailhost" + ".in"


def _png_bytes() -> bytes:
    """A valid 1x1 PNG, generated."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return (
            len(data).to_bytes(4, "big") + body + (zlib.crc32(body) & 0xFFFFFFFF).to_bytes(4, "big")
        )

    ihdr = (1).to_bytes(4, "big") + (1).to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


IMAGE_BYTES = {
    "png": _png_bytes(),
    "jpg": b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + bytes(32) + b"\xff\xd9",
    "jpeg": b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00" + bytes(32) + b"\xff\xd9",
    "gif": b"GIF89a" + bytes([1, 0, 1, 0, 0, 0, 0]) + b";",
    "webp": b"RIFF" + (26).to_bytes(4, "little") + b"WEBPVP8 " + bytes(18),
}


# --- throwaway git repo ---------------------------------------------------------------


def _git_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(home),
            "GIT_AUTHOR_NAME": "Test Author",
            "GIT_AUTHOR_EMAIL": "test-author",
            "GIT_COMMITTER_NAME": "Test Author",
            "GIT_COMMITTER_EMAIL": "test-author",
        }
    )
    return env


class Repo:
    """A git repo in tmp_path with a base commit and a head commit on top."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = _git_env(root.parent)
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        out = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip()

    def write(self, rel: str, content: str | bytes) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")

    def commit(self, files: dict[str, str | bytes], message: str) -> str:
        for rel, content in files.items():
            self.write(rel, content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


BASE_FILES: dict[str, str | bytes] = {
    "README.md": "# throwaway repo\n",
    "app/__init__.py": "",
    "evals/bars.yaml": "bars: {}\n",
    "evals/caps.yaml": "caps: {}\n",
}


def make_pr(
    tmp_path: Path,
    head_files: dict[str, str | bytes],
    base_files: dict[str, str | bytes] | None = None,
) -> tuple[Repo, str, str]:
    repo = Repo(tmp_path / "repo")
    base = repo.commit({**BASE_FILES, **(base_files or {})}, "base")
    head = repo.commit(head_files, "head")
    return repo, base, head


def run_check(repo: Repo, base: str, head: str) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.is_file(), f"{SCRIPT.relative_to(REPO_ROOT)} does not exist yet (H9)"
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "--base", base, "--head", head],
        cwd=repo.root,
        env=repo.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def finding_lines(stdout: str, path: str, category: str) -> list[str]:
    return [line for line in stdout.splitlines() if path in line and category in line]


def assert_fails_with(result: subprocess.CompletedProcess[str], path: str, category: str) -> None:
    assert result.returncode == 1, (
        f"expected exit 1 for {category} in {path}, got {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert finding_lines(result.stdout, path, category), (
        f"no stdout line names both {path!r} and {category!r}\nstdout:\n{result.stdout}"
    )


def assert_passes(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (
        f"expected exit 0, got {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


# --- H9: each category fails ----------------------------------------------------------


@pytest.mark.parametrize("ext", sorted(IMAGE_BYTES))
def test_h9_image_added_fails(tmp_path: Path, ext: str) -> None:
    rel = f"docs/photo.{ext}"
    repo, base, head = make_pr(tmp_path, {rel: IMAGE_BYTES[ext]})
    assert_fails_with(run_check(repo, base, head), rel, "image")


def test_h9_image_in_fixtures_not_listed_synthetic_fails(tmp_path: Path) -> None:
    # Only files listed in acceptance/fixtures/SYNTHETIC are exempt; living under
    # acceptance/fixtures/ is not enough.
    rel = "acceptance/fixtures/bill.png"
    repo, base, head = make_pr(
        tmp_path,
        {
            rel: IMAGE_BYTES["png"],
            "acceptance/fixtures/SYNTHETIC": "# none of the fixtures here\n",
        },
    )
    assert_fails_with(run_check(repo, base, head), rel, "image")


def test_h9_long_number_added_fails(tmp_path: Path) -> None:
    rel = "app/ids.py"
    repo, base, head = make_pr(tmp_path, {rel: f"CHAT_ID = {LONG_NUMBER}\n"})
    assert_fails_with(run_check(repo, base, head), rel, "long-number")


def test_h9_longer_number_in_text_fails(tmp_path: Path) -> None:
    rel = "notes/order.txt"
    repo, base, head = make_pr(tmp_path, {rel: f"order ref {LONG_NUMBER}{LONG_NUMBER} done\n"})
    assert_fails_with(run_check(repo, base, head), rel, "long-number")


@pytest.mark.parametrize(
    "phone",
    [
        PHONE,
        PHONE.replace(" ", "-"),
        "(" + "+91" + ") " + "98765" + " " + "43210",
    ],
    ids=["spaced", "dashed", "bracketed"],
)
def test_h9_phone_added_fails(tmp_path: Path, phone: str) -> None:
    rel = "app/contacts.py"
    repo, base, head = make_pr(tmp_path, {rel: f'COOK_PHONE = "{phone}"\n'})
    assert_fails_with(run_check(repo, base, head), rel, "phone")


def test_h9_email_added_fails(tmp_path: Path) -> None:
    rel = "app/contacts.py"
    repo, base, head = make_pr(tmp_path, {rel: f'OWNER = "{EMAIL}"\n'})
    assert_fails_with(run_check(repo, base, head), rel, "email")


def test_h9_email_added_to_existing_file_fails(tmp_path: Path) -> None:
    rel = "README.md"
    repo, base, head = make_pr(tmp_path, {rel: f"# throwaway repo\n\nContact: {EMAIL}\n"})
    assert_fails_with(run_check(repo, base, head), rel, "email")


@pytest.mark.parametrize(
    "rel",
    [
        "evals/sets/planner.jsonl",
        "evals/labels.csv",
        "evals/README.md",
        "evals/run_helpers.py",
    ],
)
def test_h9_evals_file_other_than_allowed_fails(tmp_path: Path, rel: str) -> None:
    repo, base, head = make_pr(tmp_path, {rel: "{}\n"})
    assert_fails_with(run_check(repo, base, head), rel, "evals-file")


def test_h9_one_line_per_finding(tmp_path: Path) -> None:
    repo, base, head = make_pr(
        tmp_path,
        {
            "a/one.txt": f"mail {EMAIL}\n",
            "b/two.txt": f"call {PHONE}\n",
            "c/three.png": IMAGE_BYTES["png"],
        },
    )
    result = run_check(repo, base, head)
    assert_fails_with(result, "a/one.txt", "email")
    assert_fails_with(result, "b/two.txt", "phone")
    assert_fails_with(result, "c/three.png", "image")


# --- H9: clean diffs pass ------------------------------------------------------------


def test_h9_clean_diff_passes(tmp_path: Path) -> None:
    repo, base, head = make_pr(
        tmp_path,
        {
            "app/plan.py": (
                "from datetime import date\n\n"
                f"LOCKED = {SHORT_NUMBER}  # eight digits, below the threshold\n"
                "PORTIONS = 4\n\n"
                "def today() -> date:\n"
                "    return date.today()\n"
            ),
            "docs/notes.md": "# Notes\n\nLunch at 13:00, dinner at 20:30.\n",
        },
    )
    assert_passes(run_check(repo, base, head))


@pytest.mark.parametrize("rel", ["evals/run.py", "evals/bars.yaml", "evals/caps.yaml"])
def test_h9_allowed_evals_files_pass(tmp_path: Path, rel: str) -> None:
    repo, base, head = make_pr(tmp_path, {rel: "# allowed file, changed\nx: 1\n"})
    assert_passes(run_check(repo, base, head))


def test_h9_only_added_lines_are_checked(tmp_path: Path) -> None:
    # Personal data already on base is not this PR's doing; only what the diff adds
    # is checked.
    repo, base, head = make_pr(
        tmp_path,
        base_files={"legacy.txt": f"old {EMAIL} {PHONE} {LONG_NUMBER}\n"},
        head_files={"legacy.txt": f"old {EMAIL} {PHONE} {LONG_NUMBER}\nnew clean line\n"},
    )
    assert_passes(run_check(repo, base, head))


def test_h9_removing_personal_data_passes(tmp_path: Path) -> None:
    repo, base, head = make_pr(
        tmp_path,
        base_files={"legacy.txt": f"old {EMAIL}\n", "old.png": IMAGE_BYTES["png"]},
        head_files={"legacy.txt": "scrubbed\n"},
    )
    repo.git("rm", "-q", "old.png")
    repo.git("commit", "-q", "--amend", "--no-edit")
    head = repo.git("rev-parse", "HEAD")
    assert_passes(run_check(repo, base, head))


# --- H9: fixtures listed in acceptance/fixtures/SYNTHETIC pass -------------------------


def test_h9_synthetic_fixture_passes(tmp_path: Path) -> None:
    synthetic = (
        "# Synthetic fixtures: made up for tests, no real household data.\n"
        "\n"
        "acceptance/fixtures/bill.png\n"
        "acceptance/fixtures/contacts.txt\n"
        "\n"
        "# trailing comment\n"
    )
    repo, base, head = make_pr(
        tmp_path,
        {
            "acceptance/fixtures/SYNTHETIC": synthetic,
            "acceptance/fixtures/bill.png": IMAGE_BYTES["png"],
            "acceptance/fixtures/contacts.txt": (
                f"cook: {PHONE}\nowner: {EMAIL}\nchat: {LONG_NUMBER}\n"
            ),
        },
    )
    assert_passes(run_check(repo, base, head))


def test_h9_synthetic_list_exempts_only_listed_files(tmp_path: Path) -> None:
    repo, base, head = make_pr(
        tmp_path,
        {
            "acceptance/fixtures/SYNTHETIC": "acceptance/fixtures/contacts.txt\n",
            "acceptance/fixtures/contacts.txt": f"owner: {EMAIL}\n",
            "acceptance/fixtures/other.txt": f"owner: {EMAIL}\n",
        },
    )
    result = run_check(repo, base, head)
    assert_fails_with(result, "acceptance/fixtures/other.txt", "email")
    assert not [
        line for line in result.stdout.splitlines() if "acceptance/fixtures/contacts.txt" in line
    ], f"listed synthetic fixture was reported\nstdout:\n{result.stdout}"


def test_h9_synthetic_list_read_at_head(tmp_path: Path) -> None:
    # The exemption list is read as it exists at head: a fixture added and listed in
    # the same PR is exempt.
    repo, base, head = make_pr(
        tmp_path,
        base_files={"acceptance/fixtures/SYNTHETIC": "# empty\n"},
        head_files={
            "acceptance/fixtures/SYNTHETIC": "# list\nacceptance/fixtures/menu.webp\n",
            "acceptance/fixtures/menu.webp": IMAGE_BYTES["webp"],
        },
    )
    assert_passes(run_check(repo, base, head))


# --- H9: runs on every PR -----------------------------------------------------------


def test_h9_ci_runs_check_on_every_pr() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request" in text, "ci.yml no longer triggers on pull_request"
    run_lines = [line for line in text.splitlines() if "harness/pii_check.py" in line]
    assert run_lines, "ci.yml has no step running harness/pii_check.py"
    assert "--base" in text and "--head" in text, "pii_check step must pass --base and --head"
