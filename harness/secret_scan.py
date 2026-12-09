"""H8 secret scan: fail a PR whose diff adds a secret.

Usage: python harness/secret_scan.py --diff <unified-diff-file> [--diff <file> ...]

Scans only added lines ("+") of a unified diff (plain `git diff` or `git log -p`), so
removing a leaked key passes. A hit prints the file, the line number in the new file and
the kind of secret, never the value, and exits 1. A clean diff exits 0. Bad input exits 2.

Patterns are kept here, not in a config file, so a PR that weakens one shows up in this
file's diff for the reviewer. They are written so that they do not match their own source.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# (kind, pattern). Kinds are what the output names.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic api key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    # Bot id (digits), colon, 35-character secret. Digit count kept loose (brief: \d+).
    # May follow "bot", as in the Bot API URL path ".../bot<token>/sendMessage".
    (
        "telegram bot token",
        re.compile(
            r"(?:(?<=[Bb][Oo][Tt])|(?<![A-Za-z0-9_]))\d{5,}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"
        ),
    ),
    ("private key block", re.compile(r"-{5}BEGIN[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-{5}")),
    ("fly.io token", re.compile(r"\bfo1_[A-Za-z0-9_-]{20,}")),
    ("fly.io token", re.compile(r"\bFlyV1\s+fm\d_[A-Za-z0-9+/=_-]{20,}")),
)

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
COMMIT = re.compile(r"^commit ([0-9a-f]{7,40})\b")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str
    commit: str | None = None

    def __str__(self) -> str:
        where = f" (commit {self.commit[:12]})" if self.commit else ""
        return f"{self.path}:{self.line}: possible {self.kind}{where}"


def scan_diff(text: str) -> list[Finding]:
    """Return one finding per (added line, kind). Never stores the matched value."""
    findings: list[Finding] = []
    path = "?"
    commit: str | None = None
    new_line = 0
    in_hunk = False
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            in_hunk = False
            # "diff --git a/x b/x": fallback name until "+++ b/x" is seen.
            path = raw.rsplit(" b/", 1)[-1] if " b/" in raw else "?"
            continue
        m = COMMIT.match(raw)
        if m and not in_hunk:
            commit = m.group(1)
            continue
        if not in_hunk:
            if raw.startswith("+++ "):
                target = raw[4:].strip()
                if target != "/dev/null":
                    path = target[2:] if target.startswith("b/") else target
                continue
            hm = HUNK.match(raw)
            if hm:
                in_hunk = True
                new_line = int(hm.group(1))
            continue
        # Inside a hunk.
        hm = HUNK.match(raw)
        if hm:
            new_line = int(hm.group(1))
            continue
        if raw.startswith("+"):
            content = raw[1:]
            seen: set[str] = set()
            for kind, pattern in PATTERNS:
                if kind not in seen and pattern.search(content):
                    seen.add(kind)
                    findings.append(Finding(path, new_line, kind, commit))
            new_line += 1
        elif raw.startswith(" "):
            new_line += 1
        elif raw.startswith("-") or raw.startswith("\\"):
            pass
        else:
            # Anything else ends the hunk (next commit header, blank separator, ...).
            in_hunk = False
            m = COMMIT.match(raw)
            if m:
                commit = m.group(1)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--diff", action="append", required=True, type=Path, help="diff file")
    args = parser.parse_args(argv)
    findings: list[Finding] = []
    for diff_path in args.diff:
        try:
            text = diff_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"secret scan: cannot read {diff_path}: {exc.strerror}", file=sys.stderr)
            return 2
        findings.extend(scan_diff(text))
    if not findings:
        print("secret scan: no secrets found in added lines")
        return 0
    unique = list(dict.fromkeys(findings))
    for finding in unique:
        # GitHub annotation on the file and line; the message never holds the value.
        print(f"::error file={finding.path},line={finding.line}::{finding}")
    print(
        f"secret scan: {len(unique)} possible secret(s). Remove the value, rotate the "
        "real key if it was one, and rewrite the branch history so no commit keeps it.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
