"""Import or check the dish catalog, usual-haul and items files (F4, F6; tech-design 4.1).

    python scripts/import_catalog.py --check <file> [<file> ...]
        Validate only: no database, nothing written. One line per problem, then `<n> errors`.
        Exit 0 only when there are 0 errors.

    LADLE_DB_PATH=<db> python scripts/import_catalog.py <file> [<file> ...]
        Apply pending migrations, then write every file in one transaction. Any problem in
        any file: the problems are printed, exit 1, nothing written.

The file kind comes from its top-level key: {"dishes": [...]}, {"usual_haul": [...]} or
{"items": [...]}. When an items file is in the run, or the database already has items,
every dish main item and usual-haul item must be an items row (F6).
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

from app import db, seed  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="validate only; write nothing")
    parser.add_argument(
        "files", nargs="+", type=Path, help="catalog, usual-haul or items JSON files"
    )
    args = parser.parse_args(argv)
    paths: list[Path] = args.files

    if args.check:
        parsed = seed.check_files(paths)
        for line in parsed.errors:
            print(line)
        print(f"{len(parsed.errors)} errors")  # always `<n> errors` (tech-design 4.1)
        return 1 if parsed.errors else 0

    try:
        db_path = db.db_path_from_env()
        parsed = seed.import_files(db_path, paths)
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 1
    if parsed.errors:
        for line in parsed.errors:
            print(line)
        print(f"{len(parsed.errors)} errors; nothing imported")
        return 1
    haul = "unchanged" if parsed.haul is None else f"{len(parsed.haul)} entries"
    dishes = len({d.name_en for d in parsed.dishes})
    items = "unchanged" if parsed.items is None else f"{len({i.item for i in parsed.items})}"
    print(f"imported {dishes} dishes; usual haul {haul}; items {items}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
