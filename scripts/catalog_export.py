#!/usr/bin/env python3
"""Export public catalog fields without modifying the source database."""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog_transfer import EXPORT_COLUMNS, build_export  # noqa: E402
from core.config import DB_PATH  # noqa: E402
from core.db import connect_readonly, utcnow_iso  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--db", default=DB_PATH, type=Path)
    args = parser.parse_args(argv)
    temp_path = None
    reserved = False
    try:
        with closing(connect_readonly(args.db)) as conn:
            available = {row[1] for row in conn.execute("PRAGMA table_info(channel_catalog)")}
            columns = [column for column in EXPORT_COLUMNS if column in available]
            if "username" not in columns:
                raise ValueError("channel_catalog or its username column is missing")
            rows = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(columns)} FROM channel_catalog")]
        payload = build_export(rows, exported_at=utcnow_iso())
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.out.parent,
                                         delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(payload, temp, ensure_ascii=False, indent=1)
        with args.out.open("x", encoding="utf-8"):
            reserved = True
        os.replace(temp_path, args.out)
        reserved = False
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        if reserved:
            args.out.unlink(missing_ok=True)
    print(f"Exported {len(rows)} rows; columns: {', '.join(EXPORT_COLUMNS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
