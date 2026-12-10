"""Restore a backup into a new database path (issue A3, tech-design 11.1).

    LADLE_BACKUP_DIR=<dir> python scripts/restore.py --to <db path> [--key <key>]

Same as `python -m app.backup restore ...`; it never overwrites an existing database.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Run from a checkout without installing: make `app` importable from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import backup  # noqa: E402


def main(argv: list[str]) -> int:
    return backup.main(["restore", *argv])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
