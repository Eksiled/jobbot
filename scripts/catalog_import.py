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

from core.catalog_transfer import parse_payload, plan_import  # noqa: E402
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
            existing = []
            if args.db.exists():
                with closing(connect_readonly(args.db)) as conn:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_catalog'"
                    ).fetchone()
                    if has_table:
                        existing = [row[0] for row in conn.execute(
                            "SELECT username FROM channel_catalog")]
            plan = plan_import(rows, existing)
            added, ignored = len(plan.to_add), 0
        else:
            db = DB(args.db)
            try:
                plan = plan_import(rows, db.catalog_names())
                added, ignored = db.import_catalog_rows(plan.to_add)
            finally:
                db.close()
    except (sqlite3.Error, OverflowError, ValueError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 2
    print(f"{'Dry run: ' if args.dry_run else ''}added: {added}; "
          f"skipped as existing: {len(plan.skipped_existing) + ignored}; "
          f"rejected: {len(plan.rejected)}")
    for index, reason in plan.rejected[:10]:
        print(f"  row {index}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
