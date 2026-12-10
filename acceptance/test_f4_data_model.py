"""F4 Data model and seed import (GitHub issue #13, specs/issues.md F4).

Criterion F4 (checks), split into four parts; each test name carries its part:

    F4.1 tables    every table in tech-design 4 is created (F4's share: all but `events`,
                   which is F2's, and `llm_calls` and `runs`, which are F3's; tech-design 4,
                   table ownership note). `schema_migrations` is F1's and already exists.
    F4.2 rowver    `meals` and `proposals` carry `row_version`.
    F4.3 import    the synthetic catalog and usual-haul fixtures import.
    F4.4 check     `import_catalog.py --check` reports missing fields.

Interface contract (tech-design 4.1, plus F1's contract in test_f1_app_skeleton.py):

    app/main.py         `app`, a FastAPI app; LADLE_DB_PATH names the SQLite file; startup
                        applies every pending migration (F1). F4's tables arrive as new
                        numbered migrations, so booting the app creates them.
    scripts/import_catalog.py
        --check <file> [<file> ...]   validates only; needs no database, writes nothing; the
                        file kind comes from its top-level key (`dishes` or `usual_haul`);
                        one line per problem naming the file, the entry number (from 1), the
                        dish name if it has one, and the field; last line `<n> errors`;
                        exit 0 only with 0 errors.
        <file> [<file> ...] with LADLE_DB_PATH   applies pending migrations, validates every
                        file first (any problem: exit 1, nothing written), then writes all
                        files in one transaction. Dishes match by `name_en` (insert new,
                        update known, leave absent ones as they are); the usual haul is
                        replaced as a whole; the same import twice leaves the same rows.

Stored shapes the tests read back, from tech-design 4: `dishes.slots` and
`dishes.main_items` hold the lists (JSON text; a comma-joined `slots` is also accepted,
since the table does not fix its format); booleans are SQLite integers 0/1.

Fixtures in acceptance/fixtures/f4/ are synthetic: invented dishes and items, no household
data. Everything runs in-process or as a local subprocess on a temp DB; no network.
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
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "import_catalog.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f4"
DB_ENV = "LADLE_DB_PATH"

CATALOG = FIXTURES / "catalog.json"
CATALOG_UPDATE = FIXTURES / "catalog_update.json"
HAUL = FIXTURES / "usual_haul.json"
HAUL_UPDATE = FIXTURES / "usual_haul_update.json"
CATALOG_BAD = FIXTURES / "catalog_missing_fields.json"
HAUL_BAD = FIXTURES / "usual_haul_missing_fields.json"

# tech-design 4, transcribed: every table F4 creates and its key columns.
F4_TABLES: dict[str, set[str]] = {
    "dishes": {
        "id",
        "name_en",
        "name_ta",
        "slots",
        "main_items",
        "side",
        "repeat_gap_days",
        "photo_path",
        "active",
    },
    "audio_clips": {"id", "dish_id", "provider", "voice", "path", "chosen"},
    "items": {"item", "category", "shelf_days", "perishable", "always_stocked"},
    "item_aliases": {"raw_name", "item", "confirmed_at", "deleted"},
    "pantry_items": {
        "id",
        "item",
        "qty",
        "unit",
        "bought_on",
        "expires_on",
        "status",
        "source_line_id",
    },
    "purchases": {
        "id",
        "source",
        "store",
        "account_label",
        "order_ref",
        "purchased_on",
        "total",
        "raw_path",
        "state",
        "confirmed_at",
        "deleted",
    },
    "purchase_lines": {
        "id",
        "purchase_id",
        "raw_name",
        "item",
        "qty",
        "unit",
        "price",
        "category",
    },
    "plans": {"version", "created_at", "job", "inputs"},
    "meals": {
        "date",
        "slot",
        "position",
        "dish_id",
        "plan_version",
        "row_version",
        "locked",
        "status",
        "reason",
    },
    "notes": {
        "id",
        "text",
        "type",
        "payload",
        "effective_from",
        "expires_on",
        "created_by_role",
    },
    "capture_runs": {
        "id",
        "account_label",
        "started_at",
        "steps",
        "orders_seen",
        "orders_saved",
        "cost_usd",
        "outcome",
        "screenshots_path",
    },
    "usual_haul": {"item", "qty", "unit"},
    "days": {"date", "told_cook", "skipped_reason"},
    "alerts": {
        "kind",
        "message",
        "raised_at",
        "cleared_at",
        "notified_raise_at",
        "notified_clear_at",
    },
    "bot_offset": {"last_update_id"},
    "bot_messages": {
        "id",
        "update_id",
        "role",
        "text",
        "sent_at",
        "received_at",
        "action",
        "llm_call_id",
    },
    "proposals": {
        "id",
        "role",
        "chat_ref",
        "action",
        "fields",
        "touched_row",
        "row_version",
        "message_id",
        "created_at",
        "expires_at",
        "outcome",
        "decided_at",
        "reproposed",
    },
    "fallback_notices": {"run_id", "reasons", "sent_at"},
}

# tech-design 4 names these keys: "(pk)" or "(unique)".
F4_UNIQUE_KEYS: list[tuple[str, str]] = [
    ("items", "item"),
    ("item_aliases", "raw_name"),
    ("plans", "version"),
    ("bot_messages", "update_id"),
    ("fallback_notices", "run_id"),
]

# Tables that plainly hold household data ("Every household-data table has
# `household_id INTEGER NOT NULL DEFAULT 1`", tech-design 4). Tables whose status is
# arguable (bot_offset, alerts, capture_runs, fallback_notices ...) are left out.
HOUSEHOLD_TABLES = [
    "dishes",
    "items",
    "item_aliases",
    "pantry_items",
    "purchases",
    "purchase_lines",
    "plans",
    "meals",
    "notes",
    "usual_haul",
    "days",
    "proposals",
]


# --- helpers ---------------------------------------------------------------------------


def _boot_app(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Boot a fresh `app.main` on `db_path` so startup applies every migration (F1)."""
    monkeypatch.setenv(DB_ENV, str(db_path))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)
    try:
        module = importlib.import_module("app.main")
        from fastapi.testclient import TestClient
    except ImportError as exc:
        pytest.fail(f"F4: cannot import app.main (F1's app) to apply migrations: {exc!r}")
    with TestClient(module.app):
        pass


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, tuple[Any, ...]]:
    """name -> PRAGMA table_info row (cid, name, type, notnull, dflt_value, pk)."""
    return {r[1]: r for r in conn.execute(f'PRAGMA table_info("{table}")')}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _is_unique(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cols = _columns(conn, table)
    pk_cols = [name for name, row in cols.items() if row[5]]
    if pk_cols == [column]:
        return True
    for index in conn.execute(f'PRAGMA index_list("{table}")'):
        name, unique, partial = index[1], index[2], index[4]
        if not unique or partial:
            continue
        indexed = [r[2] for r in conn.execute(f'PRAGMA index_info("{name}")')]
        if indexed == [column]:
            return True
    return False


def _integer_affinity(declared: str) -> bool:
    # SQLite affinity rule 1: a declared type containing "INT" has INTEGER affinity.
    return "INT" in declared.upper()


def _run(args: list[str], *, cwd: Path, db_path: Path | None) -> subprocess.CompletedProcess[str]:
    if not SCRIPT.is_file():
        pytest.fail("F4: scripts/import_catalog.py does not exist (tech-design 2 and 4.1)")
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


def _copy_fixtures(dest: Path, *files: Path) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files:
        target = dest / f.name
        shutil.copyfile(f, target)
        out.append(target)
    return out


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            parsed = json.loads(text)
            assert isinstance(parsed, list)
            return parsed
        return [part.strip() for part in text.split(",") if part.strip()]
    raise AssertionError(f"F4: stored list has an unexpected type: {value!r}")


def _dish_rows(db_path: Path) -> dict[str, dict[str, Any]]:
    """Dishes by name_en, normalised to the catalog file's shape."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, name_en, name_ta, slots, main_items, side, repeat_gap_days, "
            "photo_path, active FROM dishes"
        ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for id_, name_en, name_ta, slots, main_items, side, gap, photo, active in rows:
        assert name_en not in out, f"F4: dish {name_en!r} is stored twice"
        out[name_en] = {
            "id": id_,
            "name_ta": name_ta,
            "slots": sorted(_as_list(slots)),
            "main_items": sorted(_as_list(main_items)),
            "side": bool(side),
            "repeat_gap_days": gap,
            "photo_path": photo,
            "active": bool(active),
        }
    return out


def _expected_dishes(catalog: Path) -> dict[str, dict[str, Any]]:
    """The catalog file with tech-design 4.1 defaults applied."""
    data = json.loads(catalog.read_text(encoding="utf-8"))
    return {
        d["name_en"]: {
            "name_ta": d["name_ta"],
            "slots": sorted(d["slots"]),
            "main_items": sorted(d["main_items"]),
            "side": d.get("side", False),
            "repeat_gap_days": d["repeat_gap_days"],
            "photo_path": d.get("photo_path"),
            "active": d.get("active", True),
        }
        for d in data["dishes"]
    }


def _without_id(dishes: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {k: {f: v for f, v in d.items() if f != "id"} for k, d in dishes.items()}


def _haul_rows(db_path: Path) -> list[tuple[str, float, str]]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT item, qty, unit FROM usual_haul").fetchall()
    return sorted((item, float(qty), unit) for item, qty, unit in rows)


def _expected_haul(haul: Path) -> list[tuple[str, float, str]]:
    data = json.loads(haul.read_text(encoding="utf-8"))
    return sorted((e["item"], float(e["qty"]), e["unit"]) for e in data["usual_haul"])


def _all_rows(db_path: Path, tables: list[str]) -> dict[str, list[tuple[Any, ...]]]:
    with sqlite3.connect(db_path) as conn:
        return {
            t: sorted(conn.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr)  # noqa: S608
            for t in tables
        }


# --- F4.1 every table in tech-design 4 is created --------------------------------------


def test_F4_1_every_table_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Booting on a fresh DB creates every F4 table with its tech-design 4 key columns."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        present = _tables(conn)
        missing_tables = sorted(set(F4_TABLES) - present)
        assert not missing_tables, (
            f"F4: tables from tech-design 4 not created by the migrations: {missing_tables}"
        )
        missing_columns = {
            t: sorted(cols - set(_columns(conn, t)))
            for t, cols in F4_TABLES.items()
            if cols - set(_columns(conn, t))
        }
    assert not missing_columns, f"F4: tables lack tech-design 4 key columns: {missing_columns}"


def test_F4_1_named_keys_are_unique(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Columns tech-design 4 marks "(pk)" or "(unique)" are enforced as unique."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        assert set(F4_TABLES) <= _tables(conn), "F4: tech-design 4 tables are missing"
        not_unique = [f"{t}.{c}" for t, c in F4_UNIQUE_KEYS if not _is_unique(conn, t, c)]
    assert not not_unique, f"F4: keys tech-design 4 marks pk or unique are not unique: {not_unique}"


def test_F4_1_household_tables_carry_household_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Household-data tables have `household_id INTEGER NOT NULL DEFAULT 1` (tech-design 4)."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    problems: list[str] = []
    with sqlite3.connect(db_path) as conn:
        assert set(F4_TABLES) <= _tables(conn), "F4: tech-design 4 tables are missing"
        for table in HOUSEHOLD_TABLES:
            col = _columns(conn, table).get("household_id")
            if col is None:
                problems.append(f"{table}: no household_id")
                continue
            _, _, declared, notnull, default, _ = col
            if not _integer_affinity(declared or ""):
                problems.append(f"{table}: household_id is {declared!r}, not INTEGER")
            if not notnull:
                problems.append(f"{table}: household_id allows NULL")
            if str(default).strip("'\" ()") != "1":
                problems.append(f"{table}: household_id default is {default!r}, not 1")
    assert not problems, f"F4: household_id rule broken: {problems}"


def test_F4_1_migrations_still_idempotent_with_f4_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second boot on a database that already has F4's tables changes nothing."""
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        assert set(F4_TABLES) <= _tables(conn), "F4: tech-design 4 tables are missing"
        schema_1 = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2"
        ).fetchall()
    _boot_app(db_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        schema_2 = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2"
        ).fetchall()
    assert schema_2 == schema_1, "F4: booting again changed the schema"


# --- F4.2 meals and proposals carry row_version ----------------------------------------


def test_F4_2_meals_and_proposals_carry_row_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`meals.row_version` is a NOT NULL integer; `proposals.row_version` is an integer.

    A proposal compares the touched row's version at Confirm (tech-design 1, Proposals), so
    every meal row needs one (a NULL never compares equal). A proposal may touch no row, so
    its snapshot may be NULL.
    """
    db_path = tmp_path / "ladle.db"
    _boot_app(db_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        meals = _columns(conn, "meals").get("row_version")
        proposals = _columns(conn, "proposals").get("row_version")
    assert meals is not None, "F4: meals has no row_version column"
    assert proposals is not None, "F4: proposals has no row_version column"
    assert _integer_affinity(meals[2] or ""), f"F4: meals.row_version is {meals[2]!r}"
    assert meals[3], "F4: meals.row_version allows NULL, so a stale-check can't compare it"
    assert _integer_affinity(proposals[2] or ""), f"F4: proposals.row_version is {proposals[2]!r}"


# --- F4.3 synthetic catalog and usual-haul fixtures import -----------------------------


def test_F4_3_fixtures_import(tmp_path: Path) -> None:
    """Both synthetic fixtures import into a fresh DB, with 4.1's defaults applied."""
    db_path = tmp_path / "data" / "ladle.db"
    db_path.parent.mkdir()
    result = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert result.returncode == 0, (
        f"F4: import of the synthetic fixtures failed: {_explain(result)}"
    )
    assert db_path.is_file(), "F4: import did not create the database at LADLE_DB_PATH"

    assert _without_id(_dish_rows(db_path)) == _expected_dishes(CATALOG), (
        "F4: stored dishes do not match the catalog fixture"
    )
    assert _haul_rows(db_path) == _expected_haul(HAUL), (
        "F4: stored usual haul does not match the fixture"
    )


def test_F4_3_import_twice_leaves_same_rows(tmp_path: Path) -> None:
    """Running the same import twice leaves the same rows (ids included)."""
    db_path = tmp_path / "ladle.db"
    first = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert first.returncode == 0, f"F4: first import failed: {_explain(first)}"
    rows_1 = _all_rows(db_path, ["dishes", "usual_haul"])
    assert rows_1["dishes"] and rows_1["usual_haul"], "F4: first import stored nothing"

    second = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert second.returncode == 0, f"F4: second import failed: {_explain(second)}"
    assert _all_rows(db_path, ["dishes", "usual_haul"]) == rows_1, (
        "F4: importing the same files again changed the stored rows"
    )


def test_F4_3_reimport_updates_by_name_and_replaces_haul(tmp_path: Path) -> None:
    """Known names update in place, new names insert, absent dishes stay; haul replaced."""
    db_path = tmp_path / "ladle.db"
    first = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert first.returncode == 0, f"F4: first import failed: {_explain(first)}"
    before = _dish_rows(db_path)

    second = _run([str(CATALOG_UPDATE), str(HAUL_UPDATE)], cwd=tmp_path, db_path=db_path)
    assert second.returncode == 0, f"F4: update import failed: {_explain(second)}"
    after = _dish_rows(db_path)

    updated = _expected_dishes(CATALOG_UPDATE)
    original = _expected_dishes(CATALOG)
    absent = sorted(set(original) - set(updated))
    assert absent, "fixture error: catalog_update.json should leave a dish out"

    expected = {**{n: original[n] for n in absent}, **updated}
    assert _without_id(after) == expected, (
        "F4: after re-import, dishes are not (absent ones unchanged) + (file's dishes)"
    )
    for name in set(before) & set(after):
        assert after[name]["id"] == before[name]["id"], (
            f"F4: re-import gave {name!r} a new id instead of updating it in place"
        )
    assert _haul_rows(db_path) == _expected_haul(HAUL_UPDATE), (
        "F4: the usual haul was not replaced as a whole"
    )


def test_F4_3_invalid_file_writes_nothing(tmp_path: Path) -> None:
    """Any problem in any file: exit 1 and nothing written, not even the valid file."""
    db_path = tmp_path / "ladle.db"
    first = _run([str(CATALOG), str(HAUL)], cwd=tmp_path, db_path=db_path)
    assert first.returncode == 0, f"F4: first import failed: {_explain(first)}"
    rows_before = _all_rows(db_path, ["dishes", "usual_haul"])

    bad = _run([str(CATALOG_UPDATE), str(HAUL_BAD)], cwd=tmp_path, db_path=db_path)
    assert bad.returncode == 1, f"F4: import with an invalid file must exit 1: {_explain(bad)}"
    assert _all_rows(db_path, ["dishes", "usual_haul"]) == rows_before, (
        "F4: an import with an invalid file still wrote rows"
    )

    fresh = tmp_path / "fresh.db"
    bad_fresh = _run([str(CATALOG_BAD), str(HAUL)], cwd=tmp_path, db_path=fresh)
    assert bad_fresh.returncode == 1, f"F4: invalid catalog must exit 1: {_explain(bad_fresh)}"
    if fresh.exists():
        with sqlite3.connect(fresh) as conn:
            present = _tables(conn)
            for table in ("dishes", "usual_haul"):
                if table in present:
                    count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]  # noqa: S608
                    assert count == 0, f"F4: invalid import wrote {count} rows to {table}"


# --- F4.4 --check reports missing fields -----------------------------------------------

# (entry number from 1, dish name or None, field) for every problem in each bad fixture.
CATALOG_BAD_PROBLEMS: list[tuple[int, str | None, str]] = [
    (2, None, "name_en"),
    (3, "Nameless Tongue Curry", "name_ta"),
    (4, "Slotless Porridge", "slots"),
    (5, "Breakfast Puff", "slots"),
    (6, "Itemless Thoran", "main_items"),
    (7, "Blank Item Fry", "main_items"),
    (8, "Gapless Pulao", "repeat_gap_days"),
    (9, "Zero Gap Rasam", "repeat_gap_days"),
    (10, "Half Gap Kurma", "repeat_gap_days"),
    (11, "Text Gap Biryani", "repeat_gap_days"),
    (12, "Empty Tongue Sambar", "name_ta"),
]
HAUL_BAD_PROBLEMS: list[tuple[int, str | None, str]] = [
    (2, None, "item"),
    (3, None, "item"),
    (4, None, "qty"),
    (5, None, "qty"),
    (6, None, "qty"),
    (7, None, "qty"),
    (8, None, "unit"),
    (9, None, "unit"),
]


def _has_number(text: str, n: int) -> bool:
    return re.search(rf"(?<![\d.]){n}(?![\d.])", text) is not None


def _line_for(lines: list[str], file: Path, entry: int, dish: str | None, field: str) -> str | None:
    """The first line naming this file, entry, dish (if any) and field."""
    for line in lines:
        if file.name not in line or not re.search(rf"\b{re.escape(field)}\b", line):
            continue
        rest = line.replace(str(file), " ").replace(file.name, " ")
        if dish is not None and dish not in rest:
            continue
        if _has_number(rest, entry):
            return line
    return None


def _assert_problems_reported(
    out_lines: list[str], file: Path, problems: list[tuple[int, str | None, str]]
) -> None:
    missing = [p for p in problems if _line_for(out_lines, file, p[0], p[1], p[2]) is None]
    assert not missing, (
        f"F4: --check did not report these problems in {file.name} "
        f"(entry, dish, field): {missing}\noutput:\n" + "\n".join(out_lines)
    )


def _last_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    assert lines, f"F4: --check printed nothing: {_explain(result)}"
    return lines[-1]


def test_F4_4_check_valid_fixtures_zero_errors(tmp_path: Path) -> None:
    """--check on the valid fixtures: last line `0 errors`, exit 0, no DB, nothing written."""
    work = tmp_path / "work"
    files = _copy_fixtures(work, CATALOG, HAUL)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    result = _run(["--check", *map(str, files)], cwd=work, db_path=None)
    assert result.returncode == 0, f"F4: --check on valid fixtures must exit 0: {_explain(result)}"
    assert _last_line(result) == "0 errors", f"F4: last line must be `0 errors`: {_explain(result)}"
    after = sorted(
        p.relative_to(tmp_path) for p in tmp_path.rglob("*") if "__pycache__" not in p.parts
    )
    assert after == before, f"F4: --check wrote files: {sorted(set(after) - set(before))}"


def test_F4_4_check_writes_no_database(tmp_path: Path) -> None:
    """--check with LADLE_DB_PATH set still opens and creates no database."""
    work = tmp_path / "work"
    files = _copy_fixtures(work, CATALOG, HAUL_BAD)
    db_path = tmp_path / "must_not_exist.db"
    result = _run(["--check", *map(str, files)], cwd=work, db_path=db_path)
    assert result.stdout.strip(), f"F4: --check printed nothing: {_explain(result)}"
    assert not db_path.exists(), "F4: --check created or touched the database"


def test_F4_4_check_reports_catalog_missing_fields(tmp_path: Path) -> None:
    """Each catalog problem gets a line naming file, entry, dish name and field."""
    work = tmp_path / "work"
    (bad,) = _copy_fixtures(work, CATALOG_BAD)
    result = _run(["--check", str(bad)], cwd=work, db_path=None)
    assert result.returncode != 0, f"F4: --check with errors must not exit 0: {_explain(result)}"
    n = len(CATALOG_BAD_PROBLEMS)
    assert _last_line(result) == f"{n} errors", (
        f"F4: last line must be `{n} errors`: {_explain(result)}"
    )
    _assert_problems_reported(result.stdout.splitlines(), bad, CATALOG_BAD_PROBLEMS)
    lines = [ln for ln in result.stdout.splitlines() if bad.name in ln]
    assert not any("Moonbean Stew" in ln for ln in lines), (
        "F4: --check reported a problem on the valid first dish"
    )


def test_F4_4_check_reports_haul_missing_fields(tmp_path: Path) -> None:
    """Each usual-haul problem gets a line naming file, entry and field."""
    work = tmp_path / "work"
    (bad,) = _copy_fixtures(work, HAUL_BAD)
    result = _run(["--check", str(bad)], cwd=work, db_path=None)
    assert result.returncode != 0, f"F4: --check with errors must not exit 0: {_explain(result)}"
    n = len(HAUL_BAD_PROBLEMS)
    assert _last_line(result) == f"{n} errors", (
        f"F4: last line must be `{n} errors`: {_explain(result)}"
    )
    _assert_problems_reported(result.stdout.splitlines(), bad, HAUL_BAD_PROBLEMS)


def test_F4_4_check_several_files_totals_errors(tmp_path: Path) -> None:
    """Several files in one run: each problem names its own file; the last line is the total."""
    work = tmp_path / "work"
    good, bad_cat, bad_haul = _copy_fixtures(work, CATALOG, CATALOG_BAD, HAUL_BAD)
    result = _run(["--check", str(good), str(bad_cat), str(bad_haul)], cwd=work, db_path=None)
    assert result.returncode != 0, f"F4: --check with errors must not exit 0: {_explain(result)}"
    n = len(CATALOG_BAD_PROBLEMS) + len(HAUL_BAD_PROBLEMS)
    assert _last_line(result) == f"{n} errors", (
        f"F4: last line must be `{n} errors`: {_explain(result)}"
    )
    out = result.stdout.splitlines()
    _assert_problems_reported(out, bad_cat, CATALOG_BAD_PROBLEMS)
    _assert_problems_reported(out, bad_haul, HAUL_BAD_PROBLEMS)
    assert not any(good.name in ln and bad_cat.name not in ln for ln in out[:-1]), (
        "F4: --check reported a problem in the valid catalog"
    )


def test_F4_4_check_flags_duplicate_name_and_bad_flags(tmp_path: Path) -> None:
    """A repeated name_en, and side/active that are not true/false, are reported."""
    dish = {
        "name_ta": "சோதனை",
        "slots": ["lunch"],
        "main_items": ["moonbean"],
        "repeat_gap_days": 3,
    }
    catalog = {
        "dishes": [
            {"name_en": "Twin Stew", **dish},
            {"name_en": "Twin Stew", **dish},
            {"name_en": "Wobbly Side Fry", **dish, "side": "yes"},
            {"name_en": "Maybe Active Rice", **dish, "active": "no"},
        ]
    }
    path = tmp_path / "flags.json"
    path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    result = _run(["--check", str(path)], cwd=tmp_path, db_path=None)
    assert result.returncode != 0, f"F4: --check must fail: {_explain(result)}"
    match = re.fullmatch(r"(\d+) errors", _last_line(result))
    assert match and int(match.group(1)) >= 3, f"F4: expected at least 3 errors: {_explain(result)}"
    out = result.stdout.splitlines()
    assert any(path.name in ln and "Twin Stew" in ln and "name_en" in ln for ln in out), (
        f"F4: duplicate name_en not reported: {_explain(result)}"
    )
    _assert_problems_reported(out, path, [(3, "Wobbly Side Fry", "side")])
    _assert_problems_reported(out, path, [(4, "Maybe Active Rice", "active")])


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("unknown_kind.json", '{"recipes": []}'),
        ("not_json.json", '{"dishes": [ '),
        ("not_object.json", "[]"),
    ],
)
def test_F4_4_check_rejects_unknown_or_broken_file(tmp_path: Path, name: str, content: str) -> None:
    """A file whose kind can't be told from its top-level key is an error, not a pass."""
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    result = _run(["--check", str(path)], cwd=tmp_path, db_path=None)
    assert result.returncode != 0, f"F4: --check passed an unusable file: {_explain(result)}"
    assert re.fullmatch(r"[1-9]\d* errors?", _last_line(result)), (
        f"F4: last line must count the errors: {_explain(result)}"
    )
