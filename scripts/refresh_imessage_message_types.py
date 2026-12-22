#!/usr/bin/env python3
"""
Fill unknown associated message types on exported iMessage rows.

Copies ``message.associated_message_type`` from the macOS Messages database to
rows already in data/imessage.db whose type is unknown. A row is filled only
when the source row at the same ROWID also has the same UTC second, direction,
handle and text; every other row stays unknown. Nothing else in the store
changes: not text, person links, row count or the export cursor.

A dry run opens the store read-only and leaves its schema alone. --execute adds
the nullable column first if the store does not have it.

The default store is data/imessage.db in this script's own checkout. If the
exporter runs from another checkout, pass that one's file as --imessage-db.

One run examines at most --max-rows rows. Continue a longer backfill by passing
the printed next_after_rowid as --after-rowid until complete is true. Rerunning
is safe. Output is counts only.

Usage:
    python3 scripts/refresh_imessage_message_types.py            # dry run
    python3 scripts/refresh_imessage_message_types.py --execute
"""
import argparse
import json
import logging
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from api.services.imessage import IMessageStore

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Fill unknown associated message types on exported iMessage rows"
    )
    parser.add_argument("--execute", action="store_true", help="Write values (default: dry run)")
    parser.add_argument("--max-rows", type=int, default=10_000, help="Most rows to examine in this run")
    parser.add_argument("--after-rowid", type=int, default=0, help="Resume after this rowid")
    parser.add_argument("--imessage-db", type=Path, default=PROJECT_ROOT / "data" / "imessage.db",
                        help="iMessage export database")
    parser.add_argument("--source-db", type=Path, default=None,
                        help="Messages database (default: this Mac's chat.db)")
    args = parser.parse_args(argv)
    if args.max_rows < 1:
        parser.error("--max-rows must be at least 1")
    if not args.imessage_db.exists():
        print(f"error: no iMessage export database at {args.imessage_db}", file=sys.stderr)
        return 1

    try:
        store = IMessageStore(str(args.imessage_db), ensure_schema=False)
        if args.source_db:
            store.SOURCE_DB_PATH = args.source_db
        stats = store.refresh_associated_message_types(
            max_rows=args.max_rows,
            after_rowid=args.after_rowid,
            dry_run=not args.execute,
        )
    except (OSError, sqlite3.Error) as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(json.dumps({"dry_run": not args.execute, **stats}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
