#!/usr/bin/env python3
"""Import a catalog transfer without overwriting existing channels."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog_transfer import FILL_COLUMNS, fillable, parse_payload, plan_import  # noqa: E402
from core.config import DB_PATH  # noqa: E402
from core.db import DB, connect_readonly  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--db", default=DB_PATH, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        with args.file.open(encoding="utf-8") as file:
            rows = parse_payload(json.load(file))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 2

    try:
        if args.dry_run:
            local = {}
            if args.db.exists():
                with closing(connect_readonly(args.db)) as conn:
                    available = {row[1] for row in conn.execute(
                        "PRAGMA table_info(channel_catalog)")}
                    if "username" in available:
                        columns = ["username", *(c for c in FILL_COLUMNS if c in available)]
                        query = f"SELECT {', '.join(columns)} FROM channel_catalog"
                        local = {row["username"].strip().lstrip("@").lower(): dict(row)
                                 for row in conn.execute(query)}
            plan = plan_import(rows, local)
            added, ignored = len(plan.to_add), 0
            filled = sum(fillable(row, local[row["username"]]) for row in plan.to_fill)
        else:
            db = DB(args.db)
            try:
                plan = plan_import(rows, db.catalog_names())
                added, ignored, filled = db.import_catalog_rows(plan.to_add, fill=plan.to_fill)
            finally:
                db.close()
    except (sqlite3.Error, OverflowError, ValueError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 2
    skipped = len(plan.skipped_existing) + ignored + len(plan.to_fill) - filled
    print(f"{'Dry run: ' if args.dry_run else ''}added: {added}; filled: {filled}; "
          f"skipped as existing: {skipped}; "
          f"rejected: {len(plan.rejected)}")
    for index, reason in plan.rejected[:10]:
        print(f"  row {index}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
