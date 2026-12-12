"""F6 Items seed import (GitHub issue #112, specs/issues.md F6).

Criterion F6 (checks), split into parts; each test name carries its part. The proposed
part (dish main items and usual-haul items must be `items` rows) is in its own file,
test_f6_proposed_item_references.py, so it can be dropped on its own if it is declined.

    F6.1 format     `scripts/import_catalog.py` reads a third file kind, `{"items": [...]}`.
                    Each entry: `item` (non-empty text, unique in the file), `category`
                    (text or null), `shelf_days` (whole number >= 0 or null), `perishable`
                    and `always_stocked` (true/false, default false). A field the format
                    doesn't name is an error (tech-design 4.1).
    F6.2 check      `--check` validates an items file with no database, same problem-line
                    format (file, entry number from 1, field; never prints a value), last
                    line `<n> errors`.
    F6.4 upsert     import upserts by `item` (new inserted, known updated, missing ones left
                    alone, never deleted); all files in one transaction; running it twice
                    leaves the same rows.
    F6.5 effect     with synthetic fixtures imported: a dish whose main items are all
                    `always_stocked` passes hard rule 2 (`app.rules`) with an empty pantry,
                    and `intake.apply_purchase` writes an `in_stock` pantry row for a bill
                    line on a non-staple item (and none for a staple line).
    F6.6 docs       tech-design 4.1 gains the items file format; CLAUDE.md Commands names
                    the items file in the seed import line.

(F6.3 is the proposed reference check, in its own file.)

Interface contract (tech-design 4.1 as F4 built it, plus the issue):

    scripts/import_catalog.py
        --check <file> [<file> ...]   no database, writes nothing; file kind from the
                        top-level key (`dishes`, `usual_haul`, and now `items`); one line
                        per problem naming the file, the entry number (from 1) and the
                        field; last line `<n> errors`; exit 0 only with 0 errors.
        <file> [<file> ...] with LADLE_DB_PATH   applies pending migrations, validates every
                        file first (any problem: exit 1, nothing written), then writes all
                        files in one transaction.
    items table (migration 003): item (pk), category, shelf_days, perishable,
                    always_stocked; booleans INTEGER 0/1.
    app.rules (tech-design 6.3): load_context(conn, start), Meal(date, slot, position,
                    dish_id), check(meals, ctx) -> [Violation(rule, code, ..., item)].
    app.intake (tech-design 6.2): new_purchase, save_extraction, check_and_apply,
                    Extraction, Line; a valid bill is applied at once through
                    apply_purchase, which writes one `in_stock` pantry row per line whose
                    item is a non-always-stocked `items` row.

Fixtures in acceptance/fixtures/f6/ are synthetic: invented items and dishes, no household
data. Everything runs as a local subprocess or in-process on a temp DB; no network, no
model, no Telegram.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f6"
F4_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f4"
DB_ENV = "LADLE_DB_PATH"

ITEMS = FIXTURES / "items.json"
ITEMS_UPDATE = FIXTURES / "items_update.json"
ITEMS_BAD = FIXTURES / "items_bad.json"
CATALOG = FIXTURES / "catalog.json"
HAUL = FIXTURES / "usual_haul.json"
F4_CATALOG_BAD = F4_FIXTURES / "catalog_missing_fields.json"
F4_HAUL_BAD = F4_FIXTURES / "usual_haul_missing_fields.json"

# Monday 14 Dec 2026, a cook day.
MON = date(2026, 12, 14)

# (entry number from 1, field) for every problem in items_bad.json. Entry 1 is valid;
# entry 13 repeats entry 1's item.
ITEMS_BAD_PROBLEMS: list[tuple[int, str]] = [
    (2, "item"),
    (3, "item"),
    (4, "item"),
    (5, "category"),
    (6, "shelf_days"),
    (7, "shelf_days"),
    (8, "shelf_days"),
    (9, "shelf_days"),
    (10, "perishable"),
    (11, "always_stocked"),
    (12, "shelf_life"),
    (13, "item"),
]
# Every text value in items_bad.json that could be printed contains this marker.
VALUE_MARKER = "zq"


# --- helpers ---------------------------------------------------------------------------


def _run(args: list[str], *, cwd: Path, db_path: Path | None) -> subprocess.CompletedProcess[str]:
    if not SCRIPT.is_file():
        pytest.fail("F6: scripts/import_catalog.py does not exist (F4, tech-design 4.1)")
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


def _copy(dest: Path, *files: Path) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files:
        target = dest / f.name
        shutil.copyfile(f, target)
        out.append(target)
    return out


def _last_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    assert lines, f"F6: --check printed nothing: {_explain(result)}"
    return lines[-1]


def _has_number(text: str, n: int) -> bool:
    return re.search(rf"(?<![\d.]){n}(?![\d.])", text) is not None


def _line_for(lines: list[str], file: Path, entry: int, field: str) -> str | None:
    for line in lines:
        if file.name not in line or not re.search(rf"\b{re.escape(field)}\b", line):
            continue
        rest = line.replace(str(file), " ").replace(file.name, " ")
        if _has_number(rest, entry):
            return line
    return None


def _item_rows(db_path: Path) -> dict[str, tuple[Any, ...]]:
    """item -> (category, shelf_days, perishable, always_stocked)."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT item, category, shelf_days, perishable, always_stocked FROM items"
        ).fetchall()
    out: dict[str, tuple[Any, ...]] = {}
    for item, category, shelf, perishable, stocked in rows:
        assert item not in out, f"F6: item {item!r} is stored twice"
        out[item] = (category, shelf, int(perishable), int(stocked))
    return out


def _expected_items(path: Path) -> dict[str, tuple[Any, ...]]:
    """The items file with the 4.1 defaults applied (perishable, always_stocked false)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        e["item"]: (
            e.get("category"),
            e.get("shelf_days"),
            int(bool(e.get("perishable", False))),
            int(bool(e.get("always_stocked", False))),
        )
        for e in data["items"]
    }


def _snapshot(db_path: Path, tables: list[str]) -> dict[str, list[tuple[Any, ...]]]:
    with sqlite3.connect(db_path) as conn:
        present = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        return {
            t: sorted(conn.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr)  # noqa: S608
            if t in present
            else []
            for t in tables
        }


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


def _import_ok(files: list[Path], *, cwd: Path, db_path: Path) -> None:
    result = _run([str(f) for f in files], cwd=cwd, db_path=db_path)
    assert result.returncode == 0, (
        f"F6: import of {[f.name for f in files]} failed: {_explain(result)}"
    )


def _require_items_kind(tmp_path: Path) -> None:
    """Precondition: --check reads a valid items file (0 errors). Tests that expect a refusal
    call this first, so they cannot pass just because the items kind is unknown."""
    result = _run(["--check", str(ITEMS)], cwd=tmp_path, db_path=None)
    assert result.returncode == 0 and _last_line(result) == "0 errors", (
        f"F6: import_catalog.py does not read the `items` file kind: {_explain(result)}"
    )


def _purge_app_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _import(name: str, why: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"F6: cannot import {name} ({why}): {exc!r}")


# --- F6.1 a third file kind, `{"items": [...]}` -----------------------------------------


def test_F6_1_items_file_imports_with_defaults(tmp_path: Path) -> None:
    """An items file imports into `items`; perishable and always_stocked default to false."""
    db_path = tmp_path / "ladle.db"
    _import_ok([ITEMS], cwd=tmp_path, db_path=db_path)
    assert _item_rows(db_path) == _expected_items(ITEMS), (
        "F6: the items table does not hold the items file as given (defaults: false)"
    )


def test_F6_1_items_file_with_catalog_and_haul_in_one_run(tmp_path: Path) -> None:
    """Items, catalog and usual haul together in one run all land."""
    db_path = tmp_path / "ladle.db"
    _import_ok([CATALOG, HAUL, ITEMS], cwd=tmp_path, db_path=db_path)
    assert _item_rows(db_path) == _expected_items(ITEMS)
    assert _count(db_path, "dishes") == 3, "F6: catalog dishes were not imported"
    assert _count(db_path, "usual_haul") == 3, "F6: usual haul was not imported"


def test_F6_1_invalid_items_file_writes_nothing(tmp_path: Path) -> None:
    """An items file with field errors (unknown field included) is refused: exit 1, no rows."""
    _require_items_kind(tmp_path)
    db_path = tmp_path / "ladle.db"
    result = _run([str(ITEMS_BAD)], cwd=tmp_path, db_path=db_path)
    assert result.returncode == 1, f"F6: invalid items file must exit 1: {_explain(result)}"
    assert _count(db_path, "items") == 0, "F6: an invalid items file still wrote rows"


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        ({"item": "zqok", "colour": "zqgreen"}, "colour"),
        ({"item": "zqok", "always_stocked": True, "staple": True}, "staple"),
    ],
)
def test_F6_1_unknown_field_is_an_error(tmp_path: Path, entry: dict[str, Any], field: str) -> None:
    """A field the items format doesn't name is an error, as in tech-design 4.1."""
    path = tmp_path / "items_unknown_field.json"
    path.write_text(json.dumps({"items": [entry]}), encoding="utf-8")
    result = _run(["--check", str(path)], cwd=tmp_path, db_path=None)
    assert result.returncode != 0, f"F6: unknown field {field!r} passed: {_explain(result)}"
    assert _last_line(result) == "1 errors", f"F6: expected `1 errors`: {_explain(result)}"
    assert _line_for(result.stdout.splitlines(), path, 1, field), (
        f"F6: no problem line naming entry 1 and field {field!r}: {_explain(result)}"
    )


# --- F6.2 --check validates an items file ------------------------------------------------


def test_F6_2_check_valid_items_zero_errors_no_database(tmp_path: Path) -> None:
    """--check on valid files: `0 errors`, exit 0; with LADLE_DB_PATH set, no DB is made."""
    work = tmp_path / "work"
    files = _copy(work, ITEMS, CATALOG, HAUL)
    db_path = tmp_path / "must_not_exist.db"
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    result = _run(["--check", *map(str, files)], cwd=work, db_path=db_path)
    assert result.returncode == 0, f"F6: --check on valid files must exit 0: {_explain(result)}"
    assert _last_line(result) == "0 errors", f"F6: last line must be `0 errors`: {_explain(result)}"
    assert not db_path.exists(), "F6: --check created the database"
    after = sorted(
        p.relative_to(tmp_path) for p in tmp_path.rglob("*") if "__pycache__" not in p.parts
    )
    assert after == before, f"F6: --check wrote files: {sorted(set(after) - set(before))}"


def test_F6_2_check_reports_each_items_problem(tmp_path: Path) -> None:
    """Each items problem gets a line naming the file, entry number and field."""
    work = tmp_path / "work"
    (bad,) = _copy(work, ITEMS_BAD)
    db_path = tmp_path / "must_not_exist.db"
    result = _run(["--check", str(bad)], cwd=work, db_path=db_path)
    assert result.returncode != 0, f"F6: --check with errors must not exit 0: {_explain(result)}"
    n = len(ITEMS_BAD_PROBLEMS)
    assert _last_line(result) == f"{n} errors", (
        f"F6: last line must be `{n} errors`: {_explain(result)}"
    )
    out = result.stdout.splitlines()
    missing = [p for p in ITEMS_BAD_PROBLEMS if _line_for(out, bad, p[0], p[1]) is None]
    assert not missing, (
        f"F6: --check did not report these (entry, field) problems: {missing}\n{_explain(result)}"
    )
    assert not db_path.exists(), "F6: --check created the database"


def test_F6_2_check_never_prints_a_value(tmp_path: Path) -> None:
    """Problem lines name the field, never its value (item names included)."""
    _require_items_kind(tmp_path)
    work = tmp_path / "work"
    (bad,) = _copy(work, ITEMS_BAD)
    result = _run(["--check", str(bad)], cwd=work, db_path=None)
    assert result.returncode != 0, f"F6: --check with errors must not exit 0: {_explain(result)}"
    printed = (result.stdout + result.stderr).lower()
    assert VALUE_MARKER not in printed, (
        f"F6: --check printed a value from the items file: {_explain(result)}"
    )


def test_F6_2_check_totals_errors_across_kinds(tmp_path: Path) -> None:
    """Items problems count with catalog and haul problems; the last line is the total."""
    work = tmp_path / "work"
    good_cat, bad_items, bad_haul = _copy(work, CATALOG, ITEMS_BAD, F4_HAUL_BAD)
    result = _run(["--check", str(good_cat), str(bad_items), str(bad_haul)], cwd=work, db_path=None)
    assert result.returncode != 0, f"F6: --check with errors must not exit 0: {_explain(result)}"
    # usual_haul_missing_fields.json holds 8 problems (F4.4).
    n = len(ITEMS_BAD_PROBLEMS) + 8
    assert _last_line(result) == f"{n} errors", (
        f"F6: last line must be `{n} errors`: {_explain(result)}"
    )


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("items_not_list.json", '{"items": {"item": "zqrice"}}'),
        ("items_entry_not_object.json", '{"items": ["zqrice"]}'),
        ("items_both_kinds.json", '{"items": [], "dishes": []}'),
    ],
)
def test_F6_2_check_rejects_broken_items_file(tmp_path: Path, name: str, content: str) -> None:
    """An items value that is not a list of objects, or a file of two kinds, is an error."""
    _require_items_kind(tmp_path)
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    result = _run(["--check", str(path)], cwd=tmp_path, db_path=None)
    assert result.returncode != 0, f"F6: --check passed a broken items file: {_explain(result)}"
    assert re.fullmatch(r"[1-9]\d* errors?", _last_line(result)), (
        f"F6: last line must count the errors: {_explain(result)}"
    )


# --- F6.4 upsert by item, one transaction, idempotent ------------------------------------


def test_F6_4_upsert_inserts_updates_and_keeps_missing(tmp_path: Path) -> None:
    """A second items file inserts new items, updates known ones, leaves absent ones alone,
    and never removes an item that pantry rows and aliases point at."""
    db_path = tmp_path / "ladle.db"
    _import_ok([ITEMS], cwd=tmp_path, db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pantry_items (item, qty, unit, bought_on, expires_on, status)"
            " VALUES ('moonbean', 1, 'kg', '2026-12-12', '2026-12-16', 'in_stock')"
        )
        conn.execute(
            "INSERT INTO item_aliases (raw_name, item, confirmed_at, deleted)"
            " VALUES ('synthetic moon bean', 'moonbean', '2026-12-12T10:00:00+00:00', 0)"
        )
    side_tables = _snapshot(db_path, ["pantry_items", "item_aliases"])

    _import_ok([ITEMS_UPDATE], cwd=tmp_path, db_path=db_path)

    expected = _expected_items(ITEMS)
    expected.update(_expected_items(ITEMS_UPDATE))
    assert _item_rows(db_path) == expected, (
        "F6: after the second file, items must be the first file updated by the second "
        "(known updated, new inserted, absent left as they were)"
    )
    assert _snapshot(db_path, ["pantry_items", "item_aliases"]) == side_tables, (
        "F6: importing items changed pantry rows or aliases"
    )


def test_F6_4_same_import_twice_leaves_same_rows(tmp_path: Path) -> None:
    """Running the same import twice leaves the same rows in every seed table."""
    db_path = tmp_path / "ladle.db"
    tables = ["items", "dishes", "usual_haul"]
    _import_ok([ITEMS, CATALOG, HAUL], cwd=tmp_path, db_path=db_path)
    first = _snapshot(db_path, tables)
    assert first["items"], "F6: the first import wrote no items"
    _import_ok([ITEMS, CATALOG, HAUL], cwd=tmp_path, db_path=db_path)
    assert _snapshot(db_path, tables) == first, "F6: a second identical import changed rows"


def test_F6_4_all_files_one_transaction_fresh_db(tmp_path: Path) -> None:
    """A valid items file in the same run as an invalid catalog writes no items."""
    _require_items_kind(tmp_path)
    db_path = tmp_path / "ladle.db"
    result = _run([str(ITEMS), str(F4_CATALOG_BAD)], cwd=tmp_path, db_path=db_path)
    assert result.returncode == 1, f"F6: run with an invalid file must exit 1: {_explain(result)}"
    assert _count(db_path, "items") == 0, "F6: items were written although another file failed"
    assert _count(db_path, "dishes") == 0


def test_F6_4_all_files_one_transaction_existing_db(tmp_path: Path) -> None:
    """On a seeded DB, an items update in a run with an invalid haul changes nothing."""
    db_path = tmp_path / "ladle.db"
    _import_ok([ITEMS], cwd=tmp_path, db_path=db_path)
    before = _snapshot(db_path, ["items", "usual_haul"])
    result = _run([str(ITEMS_UPDATE), str(F4_HAUL_BAD)], cwd=tmp_path, db_path=db_path)
    assert result.returncode == 1, f"F6: run with an invalid file must exit 1: {_explain(result)}"
    assert _snapshot(db_path, ["items", "usual_haul"]) == before, (
        "F6: an import with an invalid file still changed items"
    )


# --- F6.5 imported items make rule 2 and the pantry fan-out work ------------------------


@pytest.fixture
def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, int]]:
    """A temp DB with the synthetic items and catalog imported by the script; no pantry."""
    db_path = tmp_path / "ladle.db"
    _import_ok([ITEMS, CATALOG], cwd=tmp_path, db_path=db_path)
    monkeypatch.setenv(DB_ENV, str(db_path))
    _purge_app_modules(monkeypatch)
    with sqlite3.connect(db_path) as conn:
        ids = dict(conn.execute("SELECT name_en, id FROM dishes").fetchall())
        assert _count(db_path, "pantry_items") == 0
    return db_path, ids


def test_F6_5_staple_only_dish_passes_rule_2_with_empty_pantry(
    seeded: tuple[Path, dict[str, int]],
) -> None:
    """A dish whose main items are all `always_stocked` items passes rule 2 with no pantry;
    a dish with a tracked item still fails it (so the check is not vacuous)."""
    db_path, ids = seeded
    rules = _import("app.rules", "hard rules, tech-design 6.3")
    with sqlite3.connect(db_path) as conn:
        ctx = rules.load_context(conn, MON)

    staple_meal = rules.Meal(MON, "lunch", 0, ids["Sunsalt Rice"])
    rule2 = [v for v in rules.check([staple_meal], ctx) if v.rule == 2]
    assert rule2 == [], (
        "F6: a dish of always_stocked items fails rule 2 with an empty pantry after the items "
        f"import: {[(v.code, v.item) for v in rule2]}"
    )

    tracked_meal = rules.Meal(MON, "lunch", 0, ids["Moonbean Stew"])
    tracked = {(v.rule, v.code, v.item) for v in rules.check([tracked_meal], ctx) if v.rule == 2}
    assert tracked == {(2, "not_in_stock", "moonbean")}, (
        "F6: with an empty pantry only the tracked item (moonbean) should fail rule 2; the "
        f"staple (glimmer onion) is in stock: got {sorted(tracked)}"
    )


def test_F6_5_valid_bill_writes_in_stock_row_for_non_staple_item(
    seeded: tuple[Path, dict[str, int]],
) -> None:
    """After the items import, a valid bill's non-staple line becomes one `in_stock` pantry
    row (expiry from shelf_days); its staple line writes none."""
    db_path, _ = seeded
    intake = _import("app.intake", "bill intake, tech-design 6.2")
    extraction = intake.Extraction(
        store="Synthetic Store",
        purchased_on="2026-12-12",
        order_ref="F6-SYNTH-1",
        total=100.0,
        lines=[
            intake.Line(raw_name="CLOUD LEAF", qty=2, unit="bunch", price=40.0, item="cloudleaf"),
            intake.Line(raw_name="RICE 5KG", qty=5, unit="kg", price=60.0, item="rice"),
        ],
    )
    conn = sqlite3.connect(db_path)
    try:
        pid = intake.new_purchase(conn, source="photo")
        intake.save_extraction(conn, pid, extraction)
        conn.commit()
        outcome = intake.check_and_apply(conn, pid)
        conn.commit()
        assert outcome.state == "applied", f"F6: synthetic valid bill not applied: {outcome!r}"
        rows = conn.execute(
            "SELECT p.item, p.status, p.bought_on, p.expires_on FROM pantry_items p"
            " JOIN purchase_lines l ON l.id = p.source_line_id WHERE l.purchase_id = ?",
            (pid,),
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("cloudleaf", "in_stock", "2026-12-12", "2026-12-15")], (
        "F6: expected one in_stock pantry row for cloudleaf (shelf_days 3) and none for the "
        f"staple rice; got {rows}"
    )


# --- F6.6 docs: tech-design 4.1 and CLAUDE.md --------------------------------------------


def test_F6_6_tech_design_4_1_describes_items_file() -> None:
    """tech-design 4.1 gains the items file format and its fields."""
    text = (REPO_ROOT / "specs" / "tech-design.md").read_text(encoding="utf-8")
    match = re.search(r"^### 4\.1 .*?(?=^### )", text, flags=re.S | re.M)
    assert match, "F6: tech-design.md has no section 4.1"
    section = match.group(0)
    assert '{"items"' in section, 'F6: tech-design 4.1 does not give the `{"items": [...]}` format'
    missing = [
        f
        for f in ("item", "category", "shelf_days", "perishable", "always_stocked")
        if f"`{f}`" not in section
    ]
    assert not missing, f"F6: tech-design 4.1 does not name the items fields: {missing}"


def test_F6_6_claude_md_seed_import_names_items_file() -> None:
    """CLAUDE.md Commands: the seed import line mentions the items file."""
    text = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    commands = text.split("## Commands", 1)
    assert len(commands) == 2, "F6: CLAUDE.md has no Commands section"
    lines = [ln for ln in commands[1].splitlines() if "import_catalog.py" in ln]
    assert lines, "F6: CLAUDE.md Commands has no import_catalog.py line"
    assert any(re.search(r"\bitems\b", ln) for ln in lines), (
        "F6: CLAUDE.md Commands' seed import line does not mention the items file"
    )
