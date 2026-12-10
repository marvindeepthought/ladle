"""Store the week-1 told-the-cook answers (issue V1, prd 8.4, tech-design 5.1).

    python scripts/backfill_told_cook.py --check <file>
        Validate only: no database, nothing written. One line per problem, then `<n> errors`.
        Exit 0 only when there are 0 errors.

    LADLE_DB_PATH=<db> python scripts/backfill_told_cook.py <file>
        Apply pending migrations, then store every changed answer in one transaction as a
        told_cook_answered event (via backfill, device_role system). Any problem: exit 1,
        nothing written. Prints counts only.

File: {"told_cook": [{"date": "YYYY-MM-DD", "answer": "yes" | "no"}, ...]}, kept in private
project files.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# Run from a checkout without installing: make `app` importable from the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app import backfill, db  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="validate only; write nothing")
    parser.add_argument("file", type=Path, help="the answers JSON file")
    args = parser.parse_args(argv)

    if args.check:
        parsed = backfill.check_file(args.file)
        for line in parsed.errors:
            print(line)
        print(f"{len(parsed.errors)} errors")
        return 1 if parsed.errors else 0

    try:
        parsed, result = backfill.backfill(db.db_path_from_env(), args.file)
    except (RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"backfill failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    if result is None:
        for line in parsed.errors:
            print(line)
        print(f"{len(parsed.errors)} errors; nothing written")
        return 1
    print(f"stored {result.written} answers; {result.unchanged} already held that answer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
