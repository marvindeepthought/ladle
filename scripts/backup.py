"""Back up the database and media (issue A3, tech-design 11.1).

    LADLE_DB_PATH=<db> LADLE_BACKUP_DIR=<dir> python scripts/backup.py [backup|list]

With no arguments it runs `backup`. Same as `python -m app.backup`.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Run from a checkout without installing: make `app` importable from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import backup  # noqa: E402


def main(argv: list[str]) -> int:
    return backup.main(argv or ["backup"])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
