"""Make, record, choose and list the kitchen's audio clips (issue K4, tech-design 7.4).

    LADLE_DB_PATH=<db> python scripts/make_clips.py make --provider <name> --voice <v>
        [--voice <v> ...] [--dish <id> ...] [--max-new N]
        One clip per dish and voice, made once and kept forever. Prints
        `made <n>, kept <n>, failed <n>, skipped <n>, chars <n>`; exit 0 when nothing failed
        or was skipped, else 1.
    ... record --dish <id> --file <path>     a household recording becomes the chosen clip
    ... choose --clip <id>                   make that clip its dish's chosen one
    ... list
        One line per clip: `<clip id> <dish id> <provider> <voice> chosen|- ok|missing`.

Exit 2 on bad usage: an unknown provider or a bad voice is refused before the database is
opened; an unknown dish id after migrations are applied but before any clip is made.
Clips go under LADLE_MEDIA_DIR, else `media` next to the database.
Nothing printed names a dish.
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

from app import db, kitchen, tts  # noqa: E402

USAGE = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("make", help="make missing clips")
    make.add_argument("--provider", help=f"one of: {', '.join(sorted(tts.PROVIDERS))}")
    make.add_argument("--voice", action="append", required=True, help="repeat for more voices")
    make.add_argument("--dish", action="append", type=int, help="only these dish ids")
    make.add_argument("--max-new", type=int, default=50, help="most provider calls this run")
    record = sub.add_parser("record", help="store a household recording as the chosen clip")
    record.add_argument("--dish", type=int, required=True)
    record.add_argument("--file", type=Path, required=True)
    choose = sub.add_parser("choose", help="make a clip its dish's chosen one")
    choose.add_argument("--clip", type=int, required=True)
    sub.add_parser("list", help="list clips (ids and state only)")
    return parser


def _usage(message: str) -> int:
    print(f"make_clips: {message}", file=sys.stderr)
    return USAGE


def _make(
    conn: sqlite3.Connection, media: Path, args: argparse.Namespace, given: tts.TTSProvider | None
) -> int:
    provider = given
    if provider is None:
        factory = tts.PROVIDERS.get(args.provider or "")
        if factory is None:
            return _usage(f"unknown provider; one of: {', '.join(sorted(tts.PROVIDERS))}")
        try:
            provider = factory()
        except tts.TTSError as exc:
            print(f"make_clips: provider not available: {type(exc).__name__}", file=sys.stderr)
            return 1
    try:
        result = tts.make_clips(
            conn, media, provider, args.voice, dish_ids=args.dish, max_new=args.max_new
        )
    except ValueError as exc:
        return _usage(str(exc))
    print(
        f"made {result.made}, kept {result.kept}, failed {result.failed}, "
        f"skipped {result.skipped}, chars {result.chars}"
    )
    return 0 if result.failed == 0 and result.skipped == 0 else 1


def _list(conn: sqlite3.Connection, media: Path) -> int:
    rows = conn.execute(
        "SELECT id, dish_id, provider, voice, chosen, path FROM audio_clips ORDER BY id"
    ).fetchall()
    for clip_id, dish_id, provider, voice, chosen, path in rows:
        state = "ok" if kitchen.resolve_in(media, "audio", path) else "missing"
        print(f"{clip_id} {dish_id} {provider} {voice} {'chosen' if chosen else '-'} {state}")
    return 0


def main(argv: list[str] | None = None, provider: tts.TTSProvider | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "make":
        try:  # refuse a bad voice before the database is even opened
            for voice in args.voice:
                tts.check_voice(voice)
        except ValueError as exc:
            return _usage(str(exc))
        if provider is None and args.provider not in tts.PROVIDERS:
            return _usage(f"unknown provider; one of: {', '.join(sorted(tts.PROVIDERS))}")
    try:
        db_path = db.db_path_from_env()
        db.migrate(db_path)
        media = kitchen.media_dir()
        conn = db.connect(db_path)
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"make_clips: cannot open the database: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "make":
            return _make(conn, media, args, provider)
        if args.command == "list":
            return _list(conn, media)
        try:
            if args.command == "record":
                clip_id = tts.record_clip(conn, media, args.dish, args.file)
            else:
                clip_id = args.clip
                tts.choose_clip(conn, clip_id)
        except (ValueError, OSError, sqlite3.Error) as exc:
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            print(f"make_clips: {args.command} failed: {detail}", file=sys.stderr)
            return 1
        print(clip_id)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
