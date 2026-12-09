"""Personal-data check for a PR diff (harness issue H9, GitHub #8).

Fails when the diff base...head adds any of:
- an image file (by extension or by magic bytes), or a binary file that can't be inspected;
- a run of 9 or more digits (chat IDs, order numbers, account numbers);
- a phone number (+91 or bare 10-digit Indian mobile, or any +country number);
- an email address;
- a file under evals/ other than run.py, bars.yaml and caps.yaml.

Files listed in acceptance/fixtures/SYNTHETIC (read at head) are exempt. Only what the PR
adds is checked: lines already on base and deleted files are not.

The repo is public and CI logs are public, so findings name the file, line and category
but never echo the matched value.

Usage: python harness/pii_check.py --base <ref> --head <ref>   (cwd = repo root)
Exit 0 = pass, 1 = findings, 2 = the check itself could not run.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import PurePosixPath

SYNTHETIC_LIST = "acceptance/fixtures/SYNTHETIC"
EVALS_ALLOWED = frozenset({"evals/run.py", "evals/bars.yaml", "evals/caps.yaml"})

IMAGE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".heic",
        ".heif",
        ".avif",
        ".ico",
        ".svg",
    }
)
IMAGE_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",  # JPEG
    b"GIF87a",
    b"GIF89a",
    b"BM",  # BMP
    b"II*\x00",  # TIFF little-endian
    b"MM\x00*",  # TIFF big-endian
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
LONG_NUMBER_RE = re.compile(r"(?<!\d)\d{9,}(?!\d)")
PHONE_RES = (
    # Indian mobile: optional +91 / 91 / 0 prefix (bracketed or not), then 10 digits
    # starting 6-9, with at most one space, dot or dash between digits.
    re.compile(r"(?<![\w+])(?:(?:\(\s*\+?91\s*\)|\+?91|0)[\s.-]*)?[6-9](?:[\s.-]?\d){9}(?![\w])"),
    # Any number written with an international + prefix.
    re.compile(r"(?<![\w+])\+\d{1,3}[\s.-]*\(?\d{1,5}\)?(?:[\s.-]?\d){5,12}(?!\w)"),
)


@dataclass(frozen=True)
class Finding:
    path: str
    category: str
    line: int | None = None

    def render(self) -> str:
        where = f"{self.path}:{self.line}" if self.line is not None else self.path
        return f"{where}: {self.category}"


class CheckError(Exception):
    pass


def git(*args: str) -> bytes:
    result = subprocess.run(["git", *args], capture_output=True, check=False)  # noqa: S603, S607
    if result.returncode != 0:
        raise CheckError(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace')}")
    return result.stdout


def read_synthetic(head: str) -> frozenset[str]:
    try:
        raw = git("show", f"{head}:{SYNTHETIC_LIST}")
    except CheckError:
        return frozenset()
    paths = set()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            paths.add(entry.removeprefix("./"))
    return frozenset(paths)


def changed_files(base: str, head: str) -> list[str]:
    """Paths added or modified at head (deletions are skipped; renames count as added)."""
    raw = git(
        "diff", "--name-only", "-z", "--no-renames", "--diff-filter=ACMRT", f"{base}...{head}"
    )
    return [p for p in raw.decode("utf-8", errors="surrogateescape").split("\0") if p]


def is_binary(base: str, head: str, path: str) -> bool:
    raw = git("diff", "--numstat", "--no-renames", f"{base}...{head}", "--", path)
    return raw.startswith(b"-\t-\t")


def looks_like_image(path: str, head: str) -> bool:
    if PurePosixPath(path).suffix.lower() in IMAGE_EXTENSIONS:
        return True
    try:
        start = git("show", f"{head}:{path}")[:16]
    except CheckError:
        return False
    if start.startswith(IMAGE_MAGIC):
        return True
    return start[:4] == b"RIFF" and start[8:12] == b"WEBP"


def added_lines(base: str, head: str, path: str) -> list[tuple[int, str]]:
    raw = git("diff", "-U0", "--no-color", "--no-ext-diff", f"{base}...{head}", "--", path)
    lines: list[tuple[int, str]] = []
    new_line = 0
    hunk = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for line in raw.split(b"\n"):
        match = hunk.match(line)
        if match:
            new_line = int(match.group(1))
            continue
        if line.startswith(b"+++"):
            continue
        if line.startswith(b"+"):
            lines.append((new_line, line[1:].decode("utf-8", errors="replace")))
            new_line += 1
    return lines


def scan_text(text: str) -> list[str]:
    """Categories found in one added line, in a fixed order."""
    found = []
    if LONG_NUMBER_RE.search(text):
        found.append("long-number")
    if any(rx.search(text) for rx in PHONE_RES):
        found.append("phone")
    if EMAIL_RE.search(text):
        found.append("email")
    return found


def check(base: str, head: str) -> list[Finding]:
    synthetic = read_synthetic(head)
    findings: list[Finding] = []
    for path in changed_files(base, head):
        if path in synthetic:
            continue
        if path.startswith("evals/") and path not in EVALS_ALLOWED:
            findings.append(Finding(path, "evals-file"))
        binary = is_binary(base, head, path)
        if looks_like_image(path, head):
            findings.append(Finding(path, "image"))
            continue
        if binary:
            findings.append(Finding(path, "binary"))
            continue
        for lineno, text in added_lines(base, head, path):
            for category in scan_text(text):
                findings.append(Finding(path, category, lineno))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail a PR diff that adds personal data.")
    parser.add_argument("--base", required=True, help="base ref of the PR")
    parser.add_argument("--head", required=True, help="head ref of the PR")
    args = parser.parse_args(argv)
    try:
        findings = check(args.base, args.head)
    except CheckError as exc:
        print(f"pii_check: could not run: {exc}", file=sys.stderr)
        return 2
    if not findings:
        print("pii_check: no personal data found in the diff")
        return 0
    for finding in findings:
        print(finding.render())
    print(
        f"pii_check: {len(findings)} finding(s). Remove the data, or if a fixture is synthetic, "
        f"have the test author list it in {SYNTHETIC_LIST}.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
