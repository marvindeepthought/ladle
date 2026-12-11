"""D6 Restore (GitHub issue #51; specs/prd.md 13 and 12 A4, specs/tech-design.md 6.10, 11.1).

Criterion D6 (prd 13 pass line): "same week plan after restore", for a backup restored into a
fresh volume (A4). The fresh Fly volume and the bucket are the runbook's
(`specs/dry-runs.md`). The kit's part (tech-design 6.10):

    D6.fingerprint  `fingerprint`: a SHA-256 over the current meals of every date from
                    yesterday on (date, slot, position, dish id, status; `replaced` rows
                    left out), plus their count. It changes when any of those change and
                    only then.
    D6.restore      `restore-check [--key K]`: restores the newest backup (or K) from
                    `backup.store_from_env()` into a new temporary file through
                    `backup.restore` (the fresh volume's code, 11.1), applies migrations,
                    prints that copy's fingerprint beside the live one; exit 0 when they
                    match, 1 when they don't or there is nothing to restore. The live
                    database is never touched.
    D6.check        `check D6 --since` is `restore-check`: exit 0 on a match, 1 otherwise.

Backups are made with A3's own CLI (`python -m app.backup backup`) into a `DirStore`
(`LADLE_BACKUP_DIR`, a temp folder: nothing touches a bucket or the network), with the kit's
switch on, so the backup's date key is the fake date. Meals are synthetic rows in the section
4 columns.
"""

from __future__ import annotations

import contextlib
import importlib.util
import re
import sqlite3
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

KIT_FILE = Path(__file__).resolve().parent / "fixtures" / "d" / "kit.py"


def _load_kit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ladle_dryrun_kit", KIT_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ladle_dryrun_kit", module)
    spec.loader.exec_module(module)
    return module


K = _load_kit()
TAG = "D6"
SUN = K.base_sunday()
MON = SUN + timedelta(days=1)  # the fake today
HEX = re.compile(r"\b[0-9a-f]{64}\b")


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        made.backups = tmp_path / "backups"
        made.backups.mkdir()
        made.dishes = made.add_dishes(5)
        _meals(made)
        made.set_clock(K.ist(MON, 10))
        yield made


def _meals(kit: Any) -> None:
    d = kit.dishes
    rows = [
        # (date, slot, position, dish, status)
        (MON - timedelta(days=2), "lunch", 0, d[0], "planned"),  # before yesterday: left out
        (MON - timedelta(days=1), "dinner", 0, d[1], "planned"),  # yesterday: in
        (MON, "lunch", 0, d[2], "planned"),
        (MON, "dinner", 0, d[3], "changed"),
        (MON + timedelta(days=1), "lunch", 0, d[4], "planned"),
        (MON + timedelta(days=1), "lunch", 1, d[0], "replaced"),  # replaced: left out
        (MON + timedelta(days=2), "dinner", 0, d[1], "skipped"),
    ]
    with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO plans (version, created_at, job, inputs) VALUES (1, ?, 'week_plan', '{}')",
            (K.ts(K.ist(SUN, 21)),),
        )
        for day, slot, pos, dish, status in rows:
            conn.execute(
                "INSERT INTO meals (date, slot, position, dish_id, plan_version, row_version,"
                " locked, status, reason) VALUES (?, ?, ?, ?, 1, 1, 0, ?, NULL)",
                (day.isoformat(), slot, pos, dish, status),
            )


COUNTED = 5  # rows from yesterday on, `replaced` left out


def _fingerprint(kit: Any) -> str:
    res = kit.cli("fingerprint")
    assert res.code == 0, f"D6: `fingerprint` must exit 0 (6.10), got {res.code}:\n{res.text}"
    found = HEX.findall(res.out)
    assert len(set(found)) == 1, f"D6: `fingerprint` prints one SHA-256 (hex):\n{res.out}"
    assert re.search(rf"\b{COUNTED}\b", HEX.sub("", res.out)), (
        f"D6: `fingerprint` prints the count of meals it covers ({COUNTED}):\n{res.out}"
    )
    kit.assert_private(res)
    return found[0]


def _update(kit: Any, sql: str, params: tuple[Any, ...]) -> None:
    with contextlib.closing(sqlite3.connect(kit.db_path)) as conn, conn:
        assert conn.execute(sql, params).rowcount == 1, "D6 fixture: no row changed"


def _backup(kit: Any) -> str:
    res = kit.module_cli("app.backup", "backup", extra={"LADLE_BACKUP_DIR": str(kit.backups)})
    assert res.code == 0, f"D6 setup: A3's backup failed ({res.code}):\n{res.text[-1500:]}"
    return res.out.strip().splitlines()[-1].strip()


def _restore_check(kit: Any, *extra: str) -> Any:
    return kit.cli("restore-check", *extra, extra={"LADLE_BACKUP_DIR": str(kit.backups)})


def _db_files(kit: Any) -> set[str]:
    return {
        p.name
        for p in kit.db_path.parent.iterdir()
        if p.is_file() and not p.name.endswith(("-wal", "-shm", "-journal"))
    }


# --- D6.fingerprint ---------------------------------------------------------------------


def test_D6_fingerprint_covers_current_meals_from_yesterday_on(kit: Any) -> None:
    first = _fingerprint(kit)
    assert _fingerprint(kit) == first, "D6: the fingerprint is stable"
    old = (MON - timedelta(days=2)).isoformat()
    _update(kit, "UPDATE meals SET dish_id = ? WHERE date = ?", (kit.dishes[4], old))
    tue = (MON + timedelta(days=1)).isoformat()
    _update(
        kit,
        "UPDATE meals SET dish_id = ? WHERE date = ? AND position = 1",
        (kit.dishes[2], tue),
    )
    _update(
        kit,
        "UPDATE meals SET row_version = row_version + 1 WHERE date = ? AND position = 0"
        " AND slot = 'lunch'",
        (tue,),
    )
    assert _fingerprint(kit) == first, (
        "D6: the fingerprint leaves out dates before yesterday, `replaced` rows and "
        "row_version (only date, slot, position, dish id and status count)"
    )
    for sql, params in (
        ("UPDATE meals SET dish_id = ? WHERE date = ? AND position = 0", (kit.dishes[0], tue)),
        (
            "UPDATE meals SET status = 'planned' WHERE date = ?",
            ((MON + timedelta(days=2)).isoformat(),),
        ),
        (
            "UPDATE meals SET dish_id = ? WHERE date = ?",
            (kit.dishes[0], (MON - timedelta(days=1)).isoformat()),
        ),
    ):
        before = _fingerprint(kit)
        _update(kit, sql, params)
        assert _fingerprint(kit) != before, f"D6: the fingerprint must change after: {sql}"


# --- D6.restore and D6.check ------------------------------------------------------------


def test_D6_restore_check_matches_the_live_plan(kit: Any) -> None:
    live = _fingerprint(kit)
    files = _db_files(kit)
    _backup(kit)
    res = _restore_check(kit)
    assert res.code == 0, (
        f"D6: `restore-check` after a backup of an unchanged database must exit 0 (6.10), "
        f"got {res.code}:\n{res.text[-2000:]}"
    )
    shown = HEX.findall(res.out)
    assert len(shown) >= 2 and set(shown) == {live}, (
        f"D6: `restore-check` prints the restored copy's fingerprint beside the live one "
        f"(both {live[:12]}...):\n{res.out}"
    )
    kit.assert_private(res)
    assert _fingerprint(kit) == live, "D6: restore-check must never change the live database"
    assert _db_files(kit) - files == set(), (
        f"D6: restore-check left files next to the live database: {_db_files(kit) - files}"
    )
    # `check D6` is restore-check (6.10), so it reads the same store: the kit's env clears
    # every backup setting, so the DirStore is passed here as in the failing case below.
    res = kit.cli("check", "D6", "--since", K.arg(K.ist(MON, 9)),
                  extra={"LADLE_BACKUP_DIR": str(kit.backups)})  # fmt: skip
    assert res.code == 0 and res.lines("PASS") and not res.lines("FAIL"), (
        f"D6: `check D6` is restore-check: a matching restore is PASS lines, no FAIL, exit 0 "
        f"(tech-design 6.10), got exit {res.code}:\n{res.text[-3000:]}"
    )
    kit.assert_private(res)


def test_D6_restore_check_fails_when_the_plan_differs(kit: Any) -> None:
    _backup(kit)
    _update(
        kit,
        "UPDATE meals SET dish_id = ? WHERE date = ? AND slot = 'lunch'",
        (kit.dishes[0], MON.isoformat()),
    )
    res = _restore_check(kit)
    assert res.code == 1, f"D6: a restored copy that differs must exit 1, got {res.code}"
    assert len(set(HEX.findall(res.out))) == 2, (
        f"D6: restore-check prints both fingerprints, here different:\n{res.out}"
    )
    res = kit.cli("check", "D6", "--since", K.arg(K.ist(MON, 9)),
                  extra={"LADLE_BACKUP_DIR": str(kit.backups)})  # fmt: skip
    assert res.code == 1 and res.lines("FAIL"), (
        f"D6: `check D6` is restore-check: a mismatch is a FAIL line, exit 1:\n{res.text}"
    )


def test_D6_restore_check_with_no_backup_fails(kit: Any) -> None:
    res = _restore_check(kit)
    assert res.code == 1, f"D6: nothing to restore is a failure (exit 1), got {res.code}"
    res = kit.cli("restore-check")
    assert res.code != 0, "D6: no backup store configured cannot pass"


def test_D6_restore_check_key_picks_that_backup(kit: Any) -> None:
    first_key = _backup(kit)
    _update(
        kit,
        "UPDATE meals SET dish_id = ? WHERE date = ? AND slot = 'lunch'",
        (kit.dishes[0], MON.isoformat()),
    )
    res = kit.cli("clock", "step", "1d")
    assert res.code == 0, f"D6 setup: clock step failed:\n{res.text}"
    second_key = _backup(kit)
    assert first_key != second_key, "D6 setup: two backups on two fake dates have two keys"
    newest = _restore_check(kit)
    assert newest.code == 0, f"D6: the newest backup matches the live plan, got {newest.code}"
    older = _restore_check(kit, "--key", first_key)
    assert older.code == 1, (
        f"D6: `restore-check --key {first_key}` restores that (older, different) backup: "
        f"exit 1, got {older.code}"
    )
