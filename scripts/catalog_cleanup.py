#!/usr/bin/env python3
"""Report or soft-reject catalog candidates matching cleanup criteria."""
import argparse
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog_cleanup import REASONS, parse_network_list, summarize  # noqa: E402
from core.config import DB_PATH  # noqa: E402
from core.db import DB, connect_readonly  # noqa: E402


def _backup(path: Path) -> Path:
    directory = path.parent / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now()
    while True:
        target = directory / f"db.sqlite.{stamp:%Y%m%d-%H%M%S}.pre_catalog_cleanup"
        try:
            with target.open("xb"):
                pass
            break
        except FileExistsError:
            stamp += timedelta(seconds=1)
    try:
        with closing(connect_readonly(path)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _report(summary: dict, selected: set[str]) -> dict[str, str]:
    print(f"Scanned: {summary['total']}; skipped non-candidate: "
          f"{summary['skipped_non_candidate']}")
    for reason in REASONS:
        print(f"{reason}: {summary['counts'][reason]}")
        for row in summary["examples"][reason]:
            values = [str(row.get(key) if row.get(key) is not None else "-") for key in
                      ("username", "title", "posts_seen", "job_posts", "spam_share",
                       "last_post_ts")]
            print(f"  {values[0]:20.20} {values[1]:40.40} {values[2]:>6} "
                  f"{values[3]:>6} {values[4]:>8} {values[5]}")
    print("Overlaps:")
    for reasons, count in sorted(summary["overlaps"].items()):
        print(f"  {', '.join(reasons)}: {count}")
    marks = {username: ",".join(reason for reason in reasons if reason in selected)
             for username, reasons in summary["matches"].items()
             if any(reason in selected for reason in reasons)}
    print(f"Union: {summary['union']}; would mark: {len(marks)}")
    return marks


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--network-file", type=Path)
    parser.add_argument("--reasons", default=",".join(REASONS))
    parser.add_argument("--dead-days", type=int, default=90)
    parser.add_argument("--spam-min", type=float, default=0.5)
    parser.add_argument("--no-jobs-min-posts", type=int, default=30)
    parser.add_argument("--examples", type=int, default=10)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        selected = {reason.strip() for reason in args.reasons.split(",")}
        if not selected or selected - set(REASONS):
            raise ValueError("invalid reasons: " + args.reasons)
        if args.examples < 0:
            raise ValueError("examples must be non-negative")
        network = (parse_network_list(args.network_file.read_text(encoding="utf-8"))
                   if args.network_file else frozenset())
        if args.apply:
            print(f"Backup: {_backup(args.db)}")
            db = DB(args.db)
            try:
                def select(rows):
                    summary = summarize(rows, now=datetime.now(UTC), network=network,
                                        dead_days=args.dead_days, spam_min=args.spam_min,
                                        no_jobs_min_posts=args.no_jobs_min_posts,
                                        examples=args.examples)
                    return _report(summary, selected)

                _, count = db.reject_catalog_channels(select)
                print(f"Updated: {count}")
            finally:
                db.close()
        else:
            with closing(connect_readonly(args.db)) as conn:
                rows = [dict(row) for row in conn.execute("SELECT * FROM channel_catalog")]
            summary = summarize(rows, now=datetime.now(UTC), network=network,
                                dead_days=args.dead_days, spam_min=args.spam_min,
                                no_jobs_min_posts=args.no_jobs_min_posts, examples=args.examples)
            _report(summary, selected)
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f"Cleanup failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
