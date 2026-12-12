"""F6.3 (proposed) Dish and usual-haul items must be `items` rows (GitHub issue #112).

This criterion is marked "proposed" in the issue and waits for Kirushanth's confirmation.
It lives in its own file so it can be deleted on its own if he declines it; the rest of
F6 is in test_f6_items_seed.py.

    F6.3 refs   when a catalog or usual-haul file is checked or imported in the same run as
                an items file (or against a database that has items), every dish
                `main_items` name and every usual-haul `item` must be an `items` row; a
                missing one is an error naming the dish or entry, not the value.

Read as tests (interface: scripts/import_catalog.py, tech-design 4.1 as F4 built it):

  - `--check` with an items file in the run: an unknown dish main item gives one problem
    line naming the catalog file, the entry number, the dish name and `main_items`; an
    unknown usual-haul item gives one naming the haul file, the entry number and `item`;
    neither prints the missing name. The file order in the run does not matter.
  - Import against a database that already has items: the same problems refuse the import
    (exit 1, nothing written).
  - Neither an items file in the run nor items in the database: no reference check (F4's
    behaviour, which other issues' tests rely on, is unchanged).

Fixtures in acceptance/fixtures/f6/ are synthetic. The missing names carry the marker `zq`
so a printed value is easy to spot. No network.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f6"
DB_ENV = "LADLE_DB_PATH"

ITEMS = FIXTURES / "items.json"
CATALOG = FIXTURES / "catalog.json"
HAUL = FIXTURES / "usual_haul.json"
CATALOG_UNKNOWN = FIXTURES / "catalog_unknown_item.json"  # entry 2, Ghostgrain Pilaf
HAUL_UNKNOWN = FIXTURES / "usual_haul_unknown_item.json"  # entry 3
VALUE_MARKER = "zq"


def _run(args: list[str], *, cwd: Path, db_path: Path | None) -> subprocess.CompletedProcess[str]:
    if not SCRIPT.is_file():
        pytest.fail("F6.3: scripts/import_catalog.py does not exist (F4, tech-design 4.1)")
    env = dict(os.environ)
    env.pop(DB_ENV, None)
    if db_path is not None:
        env[DB_ENV] = str(db_path)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _explain(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def _last_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    assert lines, f"F6.3: --check printed nothing: {_explain(result)}"
    return lines[-1]


def _has_number(text: str, n: int) -> bool:
    return re.search(rf"(?<![\d.]){n}(?![\d.])", text) is not None


def _line_for(
    lines: list[str], file: Path, entry: int, field: str, dish: str | None = None
) -> str | None:
    for line in lines:
        if file.name not in line or not re.search(rf"\b{re.escape(field)}\b", line):
            continue
        rest = line.replace(str(file), " ").replace(file.name, " ")
        if dish is not None and dish not in rest:
            continue
        if _has_number(rest, entry):
            return line
    return None


def _count(db_path: Path, table: str) -> int:
    if not db_path.exists():
        return 0
    with sqlite3.connect(db_path) as conn:
        present = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if table not in present:
            return 0
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])  # noqa: S608


def _assert_reports_unknowns(
    result: subprocess.CompletedProcess[str], *, catalog: bool, haul: bool
) -> None:
    out = result.stdout.splitlines()
    if catalog:
        assert _line_for(out, CATALOG_UNKNOWN, 2, "main_items", "Ghostgrain Pilaf"), (
            "F6.3: no problem line naming the catalog file, entry 2, Ghostgrain Pilaf and "
            f"main_items: {_explain(result)}"
        )
    if haul:
        assert _line_for(out, HAUL_UNKNOWN, 3, "item"), (
            "F6.3: no problem line naming the usual-haul file, entry 3 and item: "
            f"{_explain(result)}"
        )
    assert VALUE_MARKER not in (result.stdout + result.stderr).lower(), (
        f"F6.3: a problem line printed the missing item name: {_explain(result)}"
    )


def test_F6_3_proposed_check_with_items_file_flags_unknown_items(tmp_path: Path) -> None:
    """--check with an items file in the run: unknown dish and haul items are errors."""
    result = _run(
        ["--check", str(CATALOG_UNKNOWN), str(HAUL_UNKNOWN), str(ITEMS)],
        cwd=tmp_path,
        db_path=None,
    )
    assert result.returncode != 0, f"F6.3: unknown items passed --check: {_explain(result)}"
    assert _last_line(result) == "2 errors", f"F6.3: expected `2 errors`: {_explain(result)}"
    _assert_reports_unknowns(result, catalog=True, haul=True)


def test_F6_3_proposed_check_known_items_pass(tmp_path: Path) -> None:
    """--check with an items file covering every dish and haul item: `0 errors`."""
    result = _run(["--check", str(CATALOG), str(HAUL), str(ITEMS)], cwd=tmp_path, db_path=None)
    assert result.returncode == 0, f"F6.3: known items failed --check: {_explain(result)}"
    assert _last_line(result) == "0 errors", f"F6.3: expected `0 errors`: {_explain(result)}"


def test_F6_3_proposed_no_items_anywhere_no_reference_check(tmp_path: Path) -> None:
    """No items file in the run and no database: unknown names are not checked (F4 as is).

    Precondition: the same files with the items file are flagged, so this cannot pass just
    because no reference check exists."""
    with_items = _run(
        ["--check", str(CATALOG_UNKNOWN), str(HAUL_UNKNOWN), str(ITEMS)],
        cwd=tmp_path,
        db_path=None,
    )
    assert _last_line(with_items) == "2 errors", (
        f"F6.3: precondition: with an items file the unknowns are errors: {_explain(with_items)}"
    )
    result = _run(["--check", str(CATALOG_UNKNOWN), str(HAUL_UNKNOWN)], cwd=tmp_path, db_path=None)
    assert result.returncode == 0, (
        f"F6.3: without an items file the reference check must not run: {_explain(result)}"
    )
    assert _last_line(result) == "0 errors", f"F6.3: expected `0 errors`: {_explain(result)}"


def test_F6_3_proposed_import_with_items_file_refuses_unknown(tmp_path: Path) -> None:
    """Import of a catalog with an unknown main item, in a run with an items file: exit 1,
    nothing written (the items file included)."""
    db_path = tmp_path / "ladle.db"
    result = _run([str(CATALOG_UNKNOWN), str(ITEMS)], cwd=tmp_path, db_path=db_path)
    assert result.returncode == 1, f"F6.3: unknown main item was imported: {_explain(result)}"
    _assert_reports_unknowns(result, catalog=True, haul=False)
    assert _count(db_path, "dishes") == 0, "F6.3: dishes written despite an unknown item"
    assert _count(db_path, "items") == 0, "F6.3: items written despite a failed run"


def test_F6_3_proposed_import_against_db_with_items(tmp_path: Path) -> None:
    """Against a database that has items, a catalog or haul alone is checked against them."""
    db_path = tmp_path / "ladle.db"
    first = _run([str(ITEMS)], cwd=tmp_path, db_path=db_path)
    assert first.returncode == 0, f"F6.3: items import failed: {_explain(first)}"

    bad_cat = _run([str(CATALOG_UNKNOWN)], cwd=tmp_path, db_path=db_path)
    assert bad_cat.returncode == 1, (
        f"F6.3: unknown main item imported against a DB with items: {_explain(bad_cat)}"
    )
    _assert_reports_unknowns(bad_cat, catalog=True, haul=False)
    assert _count(db_path, "dishes") == 0, "F6.3: dishes written despite an unknown item"

    bad_haul = _run([str(HAUL_UNKNOWN)], cwd=tmp_path, db_path=db_path)
    assert bad_haul.returncode == 1, (
        f"F6.3: unknown haul item imported against a DB with items: {_explain(bad_haul)}"
    )
    _assert_reports_unknowns(bad_haul, catalog=False, haul=True)
    assert _count(db_path, "usual_haul") == 0, "F6.3: usual haul written despite an unknown item"

    good = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert good.returncode == 0, f"F6.3: known items refused against the DB: {_explain(good)}"
    assert _count(db_path, "dishes") == 3
