"""K4 Audio and TTS clips (GitHub issue #41, specs/issues.md K4): the clip-making check.

Criteria on the issue: K6 (E2E, in `acceptance/e2e/test_k4_e2e_k6_audio_play.py`) and the
check written here:

    K4  `scripts/make_clips.py` on 3 fixture dishes with a mocked TTS -> 3 rows in
        audio_clips and 3 files.

The criterion's own test is `test_K4_make_clips_three_fixture_dishes_three_rows_three_files`.
The other tests check the rest of the same contract the criterion runs through (tech-design
7.4), each named `test_K4_<part>`: cached forever (no second call), a missing file re-made on
its row, the first voice is the default, a new clip is chosen when the dish's chosen clip file
is missing, bad usage refused before any call, the reserved provider name `recording`,
failures and the `--max-new` cost guard counted, `dish_ids`, the offline `silent` provider,
`list`, `record` and `choose`, and the default media folder.

Interface contract (tech-design 7.4, with 8.3 for the media folder and file rules):

    app.tts.TTSProvider   protocol: name (stored as audio_clips.provider), extension (with the
                          dot), synthesize(text, voice) -> bytes; raises app.tts.TTSError.
    app.tts.PROVIDERS     name -> no-argument factory; `silent` gives a 1-second silent WAV.
    app.tts.make_clips(conn, media_dir, provider, voices, *, dish_ids=None, max_new=50)
                          -> MakeResult(made, kept, failed, skipped, chars). Active dishes by
                          id (or exactly dish_ids; unknown id: ValueError, nothing made). Per
                          dish and voice: a row with the same dish, provider and voice whose
                          file resolves is kept with no call; else synthesize(name_ta, voice)
                          once, file `<media>/audio/<dish_id>/<provider>-<voice><ext>`, row
                          path relative to `<media>/audio`; a missing file's row is updated,
                          not duplicated. New clip chosen only when the dish has no chosen
                          clip whose file resolves (a stale chosen flag is then cleared).
                          Provider name `recording` is reserved (ValueError). Voice must match
                          [A-Za-z0-9_-]{1,40} (ValueError before any call).
                          TTSError or an empty answer: failed, run goes on. After max_new
                          calls the rest are skipped.
    app.tts.record_clip(conn, media_dir, dish_id, source) -> clip id (provider `recording`,
                          voice `household`, chosen, others unchosen; audio ext, <= 5 MB).
    app.tts.choose_clip(conn, clip_id)  that clip is the dish's only chosen one.
    scripts/make_clips.py main(argv=None, provider=None) -> int; LADLE_DB_PATH (migrations
                          applied), LADLE_MEDIA_DIR else `media` next to the database.
                          make: one line `made <n>, kept <n>, failed <n>, skipped <n>, chars
                          <n>`, exit 0 when nothing failed or was skipped, else 1. record /
                          choose: print the clip id, exit 0 / 1. list: `<clip id> <dish id>
                          <provider> <voice> chosen|- ok|missing`, never dish names. Exit 2 on
                          bad usage (unknown provider, bad voice) before anything is written
                          or called.

Setup: a temp `LADLE_DB_PATH` migrated by booting the F1 app (as test_b1_bot_poller.py does),
then the synthetic dishes in `acceptance/fixtures/k4/catalog.json` (3 active, 1 inactive)
written with sqlite3. The TTS is a fake provider object passed to `main(argv, provider=...)`
or `make_clips(...)`; `silent` needs no fake because it calls nothing. No network (the H7
plugin fails the run if anything tries).
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import re
import sqlite3
import sys
import wave
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "make_clips.py"
CATALOG = Path(__file__).resolve().parent / "fixtures" / "k4" / "catalog.json"
SUMMARY = re.compile(r"^made (\d+), kept (\d+), failed (\d+), skipped (\d+), chars (\d+)$")
LIST_LINE = re.compile(r"^(\d+) (\d+) (\S+) (\S+) (chosen|-) (ok|missing)$")


def _wav(frames: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


@dataclass
class FakeTTS:
    """A mocked TTS provider (tech-design 7.4 TTSProvider): records calls, never networks."""

    tts: ModuleType
    name: str = "acctest"
    extension: str = ".wav"
    fail_on: set[str] = field(default_factory=set)
    empty_on: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)
    answers: dict[tuple[str, str], bytes] = field(default_factory=dict)

    def synthesize(self, text: str, voice: str) -> bytes:
        self.calls.append((text, voice))
        if text in self.fail_on:
            raise self.tts.TTSError("synthetic failure")
        if text in self.empty_on:
            return b""
        data = _wav(400 + 10 * len(self.calls))
        self.answers[(text, voice)] = data
        return data


@dataclass
class Env:
    tts: ModuleType
    script: ModuleType
    db_path: Path
    media: Path
    dishes: list[dict[str, Any]]  # catalog entries plus their `id`, in id order

    @property
    def active(self) -> list[dict[str, Any]]:
        return [d for d in self.dishes if d.get("active", True)]

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def clips(self) -> list[tuple[int, int, str, str, str, int]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT id, dish_id, provider, voice, path, chosen FROM audio_clips ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return [tuple(r) for r in rows]  # type: ignore[misc]

    def fake(self, **kwargs: Any) -> FakeTTS:
        return FakeTTS(self.tts, **kwargs)

    def run(
        self, argv: list[str], capsys: pytest.CaptureFixture[str], provider: Any = None
    ) -> tuple[int, str]:
        capsys.readouterr()
        try:
            code = self.script.main(argv, provider=provider)
        except SystemExit as exc:  # argparse usage errors
            code = exc.code if isinstance(exc.code, int) else 2
        out, _err = capsys.readouterr()
        return code, out

    def make_direct(self, provider: Any, voices: list[str], **kwargs: Any) -> Any:
        conn = self.connect()
        try:
            return self.tts.make_clips(conn, self.media, provider, voices, **kwargs)
        finally:
            conn.close()


def _purge_app(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            monkeypatch.delitem(sys.modules, name)


def _load_script() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.fail("K4: scripts/make_clips.py does not exist (tech-design 7.4)")
    spec = importlib.util.spec_from_file_location("k4_make_clips_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        pytest.fail(f"K4: scripts/make_clips.py does not import: {exc!r}")
    if not callable(getattr(module, "main", None)):
        pytest.fail("K4: scripts/make_clips.py has no main(argv, provider) (tech-design 7.4)")
    return module


def _boot(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Migrate the temp DB by starting the F1 app once."""
    monkeypatch.setenv("LADLE_DB_PATH", str(db_path))
    _purge_app(monkeypatch)
    try:
        main = importlib.import_module("app.main")
        from fastapi.testclient import TestClient

        with TestClient(main.app):
            pass
    except ImportError as exc:
        pytest.fail(f"K4: cannot boot the F1 app to migrate the temp DB: {exc!r}")


def _seed(db_path: Path) -> list[dict[str, Any]]:
    entries = json.loads(CATALOG.read_text(encoding="utf-8"))["dishes"]
    conn = sqlite3.connect(db_path)
    try:
        for entry in entries:
            cur = conn.execute(
                "INSERT INTO dishes (name_en, name_ta, slots, main_items, side,"
                " repeat_gap_days, photo_path, active) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    entry["name_en"],
                    entry["name_ta"],
                    json.dumps(entry["slots"]),
                    json.dumps(entry["main_items"]),
                    1 if entry.get("side") else 0,
                    entry["repeat_gap_days"],
                    1 if entry.get("active", True) else 0,
                ),
            )
            entry["id"] = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return sorted(entries, key=lambda e: e["id"])


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    db_path = tmp_path / "data" / "ladle.db"
    db_path.parent.mkdir()
    media = tmp_path / "media"
    _boot(db_path, monkeypatch)
    dishes = _seed(db_path)
    monkeypatch.setenv("LADLE_DB_PATH", str(db_path))
    monkeypatch.setenv("LADLE_MEDIA_DIR", str(media))
    _purge_app(monkeypatch)
    try:
        tts = importlib.import_module("app.tts")
    except ImportError as exc:
        pytest.fail(f"K4: app.tts does not exist (tech-design 7.4): {exc!r}")
    for name in ("TTSError", "PROVIDERS", "make_clips", "record_clip", "choose_clip"):
        if not hasattr(tts, name):
            pytest.fail(f"K4: app.tts has no {name} (tech-design 7.4)")
    yield Env(tts, _load_script(), db_path, media, dishes)


def _summary(out: str) -> tuple[int, int, int, int, int]:
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    assert len(lines) == 1, f"K4: make must print exactly one line, got {len(lines)}"
    match = SUMMARY.match(lines[0])
    assert match, "K4: make's line must be `made <n>, kept <n>, failed <n>, skipped <n>, chars <n>`"
    made, kept, failed, skipped, chars = (int(g) for g in match.groups())
    return made, kept, failed, skipped, chars


# --- the criterion ---------------------------------------------------------------------------


def test_K4_make_clips_three_fixture_dishes_three_rows_three_files(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = env.fake()
    code, out = env.run(["make", "--voice", "v1"], capsys, provider=fake)
    assert code == 0, f"K4: make exited {code}, expected 0 (nothing failed or skipped)"
    expected_chars = sum(len(d["name_ta"]) for d in env.active)
    assert _summary(out) == (3, 0, 0, 0, expected_chars), (
        "K4: make on 3 active fixture dishes must report made 3, kept 0, failed 0, "
        f"skipped 0, chars {expected_chars}"
    )
    assert fake.calls == [(d["name_ta"], "v1") for d in env.active], (
        "K4: the TTS must be called once per active dish, by id, with its Tamil name"
    )

    rows = env.clips()
    assert len(rows) == 3, f"K4: expected 3 audio_clips rows, found {len(rows)}"
    audio = env.media / "audio"
    files = sorted(p for p in audio.rglob("*") if p.is_file()) if audio.is_dir() else []
    assert len(files) == 3, f"K4: expected 3 files under <media>/audio, found {len(files)}"
    for (_cid, dish_id, provider, voice, path, chosen), dish in zip(rows, env.active, strict=True):
        assert dish_id == dish["id"], "K4: rows must follow the dishes in id order"
        assert (provider, voice) == ("acctest", "v1"), (
            f"K4: row for dish {dish_id} has provider/voice {provider}/{voice}"
        )
        assert path == f"{dish_id}/acctest-v1.wav", (
            f"K4: row path {path!r} must be `<dish_id>/<provider>-<voice><ext>` relative to "
            "<media>/audio (tech-design 7.4, 8.3)"
        )
        assert chosen == 1, f"K4: dish {dish_id}'s first clip must be chosen"
        written = audio / path
        assert written.is_file(), f"K4: no file at <media>/audio/{path}"
        assert written.read_bytes() == fake.answers[(dish["name_ta"], "v1")], (
            f"K4: <media>/audio/{path} does not hold the provider's bytes"
        )
    inactive = [d["id"] for d in env.dishes if not d.get("active", True)]
    assert not [r for r in rows if r[1] in inactive], "K4: an inactive dish got a clip"
    leftovers = [p.name for p in files if not p.name.endswith(".wav")]
    assert not leftovers, f"K4: temp files left behind: {leftovers}"


# --- the rest of the contract the criterion runs through -------------------------------------


def test_K4_rerun_keeps_every_clip_and_calls_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.run(["make", "--voice", "v1"], capsys, provider=env.fake())[0] == 0
    before = env.clips()
    again = env.fake()
    code, out = env.run(["make", "--voice", "v1"], capsys, provider=again)
    assert code == 0
    assert _summary(out) == (0, 3, 0, 0, 0), "K4: a rerun must keep all 3 clips (kept 3)"
    assert again.calls == [], "K4: a clip is made once and cached forever; the rerun called TTS"
    assert env.clips() == before, "K4: a rerun changed audio_clips"


def test_K4_missing_file_is_remade_on_its_own_row(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.run(["make", "--voice", "v1"], capsys, provider=env.fake())[0] == 0
    before = env.clips()
    gone = before[1]
    (env.media / "audio" / gone[4]).unlink()
    fake = env.fake()
    code, out = env.run(["make", "--voice", "v1"], capsys, provider=fake)
    assert code == 0
    made, kept, failed, skipped, _chars = _summary(out)
    assert (made, kept, failed, skipped) == (1, 2, 0, 0), (
        "K4: one missing file must be re-made and the other two kept"
    )
    assert len(fake.calls) == 1, "K4: only the clip whose file is missing may be re-made"
    after = env.clips()
    assert len(after) == 3, "K4: re-making a missing file must update its row, not add one"
    assert after[1][0] == gone[0], "K4: the re-made clip must keep its row id"
    assert (env.media / "audio" / after[1][4]).is_file(), "K4: the re-made file is not there"


def test_K4_new_clip_is_chosen_when_the_chosen_clip_file_is_missing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.run(["make", "--voice", "v1"], capsys, provider=env.fake())[0] == 0
    dish = env.active[0]
    stale = next(r for r in env.clips() if r[1] == dish["id"])
    assert stale[5] == 1
    (env.media / "audio" / stale[4]).unlink()

    code, out = env.run(["make", "--voice", "v2"], capsys, provider=env.fake())
    assert code == 0
    assert _summary(out)[:4] == (3, 0, 0, 0), "K4: a new voice makes 3 new clips"
    rows = env.clips()
    for d in env.active:
        mine = [(r[3], r[0]) for r in rows if r[1] == d["id"] and r[5] == 1]
        if d["id"] == dish["id"]:
            assert [v for v, _ in mine] == ["v2"], (
                "K4: when the dish's chosen clip file is missing, the new clip must be the "
                "dish's only chosen one (the stale chosen flag cleared)"
            )
        else:
            assert [v for v, _ in mine] == ["v1"], (
                f"K4: dish {d['id']}'s chosen clip still resolves; the new voice must not "
                "take its place"
            )


def test_K4_new_clip_is_chosen_when_a_chosen_recording_file_is_missing(
    env: Env, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    dish = env.active[0]
    source = tmp_path / "take.wav"
    source.write_bytes(_wav(800))
    code, out = env.run(["record", "--dish", str(dish["id"]), "--file", str(source)], capsys)
    assert code == 0, f"K4: record exited {code}"
    rec_id = int(out.strip().splitlines()[-1])
    rec = next(r for r in env.clips() if r[0] == rec_id)
    (env.media / "audio" / rec[4]).unlink()

    result = env.make_direct(env.fake(), ["v1"], dish_ids=[dish["id"]])
    assert (result.made, result.failed) == (1, 0)
    rows = [r for r in env.clips() if r[1] == dish["id"]]
    chosen = [(r[2], r[3]) for r in rows if r[5] == 1]
    assert chosen == [("acctest", "v1")], (
        "K4: a chosen recording whose file is missing must give way to the new clip "
        f"(chosen now {chosen})"
    )


def test_K4_provider_name_recording_is_reserved(env: Env) -> None:
    fake = env.fake(name="recording")
    with pytest.raises(ValueError):
        env.make_direct(fake, ["v1"])
    assert fake.calls == [], "K4: the reserved provider name must be refused before any call"
    assert env.clips() == [], "K4: the reserved provider name must write no row"
    audio = env.media / "audio"
    written = [p for p in audio.rglob("*") if p.is_file()] if audio.is_dir() else []
    assert written == [], "K4: the reserved provider name must write no file"


def test_K4_second_voice_adds_clips_and_first_voice_stays_chosen(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = env.fake()
    code, out = env.run(["make", "--voice", "v1", "--voice", "v2"], capsys, provider=fake)
    assert code == 0
    assert _summary(out)[:4] == (6, 0, 0, 0), "K4: 3 dishes x 2 voices must make 6 clips"
    expected_calls = [(d["name_ta"], v) for d in env.active for v in ("v1", "v2")]
    assert fake.calls == expected_calls, "K4: order is each dish by id, then each voice"
    by_dish: dict[int, dict[str, int]] = {}
    for _cid, dish_id, _p, voice, _path, chosen in env.clips():
        by_dish.setdefault(dish_id, {})[voice] = chosen
    for dish in env.active:
        assert by_dish.get(dish["id"]) == {"v1": 1, "v2": 0}, (
            f"K4: dish {dish['id']}: the first voice made must be the only chosen clip"
        )


@pytest.mark.parametrize(
    "argv",
    [
        ["make", "--voice", "bad voice"],
        ["make", "--voice", "../escape"],
        ["make", "--voice", "v" * 41],
        ["make", "--voice", "ok", "--voice", "no/slash"],
    ],
    ids=["space", "dotdot", "too_long", "slash_second"],
)
def test_K4_bad_voice_exits_2_before_any_call(
    env: Env, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    fake = env.fake()
    code, _out = env.run(argv, capsys, provider=fake)
    assert code == 2, f"K4: a bad voice must exit 2 (bad usage), got {code}"
    assert fake.calls == [], "K4: a bad voice must be refused before any TTS call"
    assert env.clips() == [], "K4: a bad voice must write nothing"
    with pytest.raises(ValueError):
        env.make_direct(env.fake(), ["bad voice"])
    assert env.clips() == []


def test_K4_unknown_provider_exits_2_and_writes_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "no-such-provider" not in env.tts.PROVIDERS
    code, _out = env.run(["make", "--provider", "no-such-provider", "--voice", "v1"], capsys)
    assert code == 2, f"K4: an unknown provider must exit 2, got {code}"
    assert env.clips() == [], "K4: an unknown provider must write nothing"


def test_K4_tts_error_and_empty_answer_count_as_failed_and_the_run_goes_on(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second, third = env.active
    fake = env.fake(fail_on={first["name_ta"]}, empty_on={second["name_ta"]})
    code, out = env.run(["make", "--voice", "v1"], capsys, provider=fake)
    assert code == 1, "K4: make must exit 1 when a clip failed"
    made, kept, failed, skipped, _chars = _summary(out)
    assert (made, kept, failed, skipped) == (1, 0, 2, 0), (
        "K4: a TTSError and an empty answer are 2 failed; the third dish is still made"
    )
    rows = env.clips()
    assert [r[1] for r in rows] == [third["id"]], (
        "K4: only the dish whose clip was made may have a row"
    )
    assert (env.media / "audio" / rows[0][4]).is_file()


def test_K4_max_new_skips_the_rest_without_calling(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = env.fake()
    code, out = env.run(["make", "--voice", "v1", "--max-new", "2"], capsys, provider=fake)
    assert code == 1, "K4: make must exit 1 when clips were skipped"
    made, kept, failed, skipped, _chars = _summary(out)
    assert (made, kept, failed, skipped) == (2, 0, 0, 1), (
        "K4: --max-new 2 on 3 dishes must make 2 and skip 1"
    )
    assert len(fake.calls) == 2, "K4: no provider call past --max-new (cost guard)"
    assert len(env.clips()) == 2


def test_K4_dish_ids_limits_the_run_and_an_unknown_id_makes_nothing(env: Env) -> None:
    first, _second, third = env.active
    fake = env.fake()
    with pytest.raises(ValueError):
        env.make_direct(fake, ["v1"], dish_ids=[first["id"], 999_999])
    assert fake.calls == [] and env.clips() == [], "K4: an unknown dish id must make nothing"

    result = env.make_direct(fake, ["v1"], dish_ids=[third["id"]])
    assert (result.made, result.kept, result.failed, result.skipped) == (1, 0, 0, 0)
    assert result.chars == len(third["name_ta"]), "K4: chars counts the characters sent"
    assert [r[1] for r in env.clips()] == [third["id"]], "K4: only the named dish gets a clip"


def test_K4_silent_provider_makes_one_second_wavs_offline(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "silent" in env.tts.PROVIDERS, "K4: the `silent` provider must be registered"
    code, out = env.run(["make", "--provider", "silent", "--voice", "dry"], capsys)
    assert code == 0, f"K4: make with the silent provider exited {code}"
    assert _summary(out)[:4] == (3, 0, 0, 0)
    rows = env.clips()
    assert {r[2] for r in rows} == {"silent"}, "K4: provider column must be `silent`"
    for row in rows:
        assert row[4] == f"{row[1]}/silent-dry.wav"
        with wave.open(str(env.media / "audio" / row[4]), "rb") as clip:
            seconds = clip.getnframes() / clip.getframerate()
        assert abs(seconds - 1.0) < 0.05, f"K4: silent clip lasts {seconds:.2f} s, expected 1 s"


def test_K4_list_shows_ids_and_state_never_dish_names(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.run(["make", "--voice", "v1"], capsys, provider=env.fake())[0] == 0
    rows = env.clips()
    (env.media / "audio" / rows[0][4]).unlink()
    code, out = env.run(["list"], capsys)
    assert code == 0
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    assert len(lines) == 3, "K4: list prints one line per clip"
    for line, (cid, dish_id, provider, voice, _path, chosen) in zip(lines, rows, strict=True):
        match = LIST_LINE.match(line)
        assert match, (
            "K4: list line must be `<clip id> <dish id> <provider> <voice> chosen|- ok|missing`"
        )
        state = "missing" if cid == rows[0][0] else "ok"
        assert match.groups() == (
            str(cid),
            str(dish_id),
            provider,
            voice,
            "chosen" if chosen else "-",
            state,
        ), f"K4: list line for clip {cid} is wrong"
    for dish in env.dishes:
        assert dish["name_en"] not in out and dish["name_ta"] not in out, (
            "K4: list must never print dish names"
        )


def test_K4_record_and_choose(env: Env, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    dish = env.active[0]
    assert env.run(["make", "--voice", "v1"], capsys, provider=env.fake())[0] == 0
    made_id = next(r[0] for r in env.clips() if r[1] == dish["id"])

    source = tmp_path / "household take.wav"
    source.write_bytes(_wav(1200))
    code, out = env.run(["record", "--dish", str(dish["id"]), "--file", str(source)], capsys)
    assert code == 0, f"K4: record exited {code}"
    rec_id = int(out.strip().splitlines()[-1])
    rows = {r[0]: r for r in env.clips()}
    rec = rows[rec_id]
    assert (rec[1], rec[2], rec[3], rec[5]) == (dish["id"], "recording", "household", 1), (
        "K4: a recording is provider `recording`, voice `household`, chosen"
    )
    assert re.fullmatch(rf"{dish['id']}/recording-\d+\.wav", rec[4]), (
        f"K4: recording path {rec[4]!r} must be `<dish_id>/recording-<n><ext>`"
    )
    assert (env.media / "audio" / rec[4]).read_bytes() == source.read_bytes()
    assert rows[made_id][5] == 0, "K4: recording must clear chosen on the dish's other clips"

    bad = tmp_path / "notes.txt"
    bad.write_text("not audio\n", encoding="utf-8")
    count = len(env.clips())
    code, _ = env.run(["record", "--dish", str(dish["id"]), "--file", str(bad)], capsys)
    assert code == 1, "K4: a non-audio recording must fail (exit 1)"
    assert len(env.clips()) == count, "K4: a refused recording must write no row"

    code, out = env.run(["choose", "--clip", str(made_id)], capsys)
    assert code == 0 and out.strip().splitlines()[-1] == str(made_id)
    chosen = [r[0] for r in env.clips() if r[1] == dish["id"] and r[5] == 1]
    assert chosen == [made_id], "K4: choose makes that clip the dish's only chosen one"
    others = [r for r in env.clips() if r[1] != dish["id"]]
    assert all(r[5] == 1 for r in others), "K4: choose must not touch other dishes' clips"


def test_K4_media_folder_defaults_next_to_the_database(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LADLE_MEDIA_DIR")
    _purge_app(monkeypatch)  # in case the media folder is read at import time
    env.script = _load_script()
    code, _out = env.run(["make", "--voice", "v1"], capsys, provider=env.fake())
    assert code == 0
    default = env.db_path.parent / "media" / "audio"
    for row in env.clips():
        assert (default / row[4]).is_file(), (
            "K4: with LADLE_MEDIA_DIR unset, clips go to `media` next to the database"
        )
