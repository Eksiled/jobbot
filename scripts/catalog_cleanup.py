#!/usr/bin/env python3
"""Report or soft-reject candidates; apply backups are taken after DB migration."""
import argparse
import glob
import logging
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.catalog import aggregator_streak, is_aggregator  # noqa: E402
from core.catalog_cleanup import (  # noqa: E402
    DEFAULT_REASONS,
    JOB_SHARE_GUARD,
    JOB_SHARE_MIN_POSTS,
    REASONS,
    SPAM_MIN_POSTS,
    parse_network_list,
    summarize,
)
from core.catalog_labels import select_samples  # noqa: E402
from core.config import DB_PATH  # noqa: E402
from core.db import DB, connect_readonly  # noqa: E402
from scripts.catalog_build import POOL_GLOB, collect_from_pools, load_onboard_config  # noqa: E402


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


def _report(summary: dict, selected: set[str], streaks: dict[str, int] | None = None) -> dict[str, str]:
    print(f"Scanned: {summary['total']}; skipped non-candidate: "
          f"{summary['skipped_non_candidate']}")
    print(f"Unparsed timestamps: {summary['unparsed_ts']}")
    print(f"Selected reasons: {', '.join(reason for reason in REASONS if reason in selected)}")
    for reason in REASONS:
        selection = "selected" if reason in selected else "not selected"
        print(f"{reason}: {summary['counts'][reason]} ({selection})")
        for row in summary["examples"][reason]:
            values = [str(row.get(key) if row.get(key) is not None else "-") for key in
                      ("username", "title", "posts_seen", "job_posts", "spam_share",
                       "last_post_ts", "kind", "purpose", "liveness")]
            print(f"  {values[0]:20.20} {values[1]:40.40} {values[2]:>6} "
                  f"{values[3]:>6} {values[4]:>8} {values[5]} "
                  f"kind={values[6]} purpose={values[7]} liveness={values[8]}"
                  + (f" streak={streaks.get(values[0].strip().lstrip('@').lower(), 0)}"
                     if reason == 'aggregator' and streaks is not None else ''))
    print("Overlaps:")
    for reasons, count in sorted(summary["overlaps"].items()):
        print(f"  {', '.join(reasons)}: {count}")
    marks = _marks(summary, selected)
    print(f"Union: {summary['union']}; would mark: {len(marks)}")
    return marks


def _shortlist_report(summary: dict, selected: set[str]) -> None:
    print("Shortlist matches:")
    for row, reasons in summary["shortlist"]:
        reasons = [reason for reason in reasons if reason in selected]
        if not reasons:
            continue
        print(f"  {row['username']} | {row['title']} | {','.join(reasons)} | "
              f"kind={row['kind']} purpose={row['purpose']} liveness={row['liveness']} | "
              f"{row['job_posts']}/{row['posts_seen']}")


def _marks(summary: dict, selected: set[str]) -> dict[str, str]:
    return {username: ",".join(reason for reason in reasons if reason in selected)
             for username, reasons in summary["matches"].items()
             if any(reason in selected for reason in reasons)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--network-file", type=Path)
    parser.add_argument("--pools", default=POOL_GLOB)
    parser.add_argument("--aggregator-streak", type=int)
    parser.add_argument("--reasons", default=",".join(DEFAULT_REASONS))
    parser.add_argument("--dead-days", type=int, default=90)
    parser.add_argument("--spam-min", type=float, default=0.5)
    parser.add_argument("--spam-min-posts", type=int, default=SPAM_MIN_POSTS)
    parser.add_argument("--no-jobs-min-posts", type=int, default=30)
    parser.add_argument("--job-share-guard", type=float, default=JOB_SHARE_GUARD)
    parser.add_argument("--job-share-min-posts", type=int, default=JOB_SHARE_MIN_POSTS)
    parser.add_argument("--examples", type=int, default=10)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--shortlist-report", action="store_true")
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
        onboard = load_onboard_config()
        threshold = args.aggregator_streak if args.aggregator_streak is not None else onboard.aggregator_streak
        if threshold < 1:
            raise ValueError("aggregator streak must be at least 1")
        pools = collect_from_pools(args.pools)
        streaks = {name: aggregator_streak(rec['posts'], employer_hosts=onboard.aggregator_link_hosts)
                   for name, rec in pools.items()}
        # No pool files = unknown preview state: 'unavailable' must not fire (class B).
        with_posts = (frozenset(name.strip().lstrip("@").lower() for name, rec in pools.items()
                                if select_samples(rec))
                      if glob.glob(args.pools) else None)
        aggregators = frozenset(name for name, streak in streaks.items()
                                if name not in onboard.aggregator_allow_channels
                                and is_aggregator(streak, min_streak_exclusive=threshold))
        if args.apply:
            db = DB(args.db)
            try:
                summary = None

                def select(rows):
                    nonlocal summary
                    summary = summarize(rows, now=datetime.now(UTC), network=network, aggregator=aggregators,
                                        aggregator_allow=frozenset(onboard.aggregator_allow_channels),
                                        dead_days=args.dead_days, spam_min=args.spam_min,
                                        spam_min_posts=args.spam_min_posts,
                                        no_jobs_min_posts=args.no_jobs_min_posts,
                                        with_posts=with_posts,
                                        job_share_guard=args.job_share_guard,
                                        job_share_min_posts=args.job_share_min_posts,
                                        examples=args.examples, warn_unparsed=False)
                    return _marks(summary, selected)

                _, count, backup = db.reject_catalog_channels(
                    select, before=lambda: _backup(args.db),
                    set_kind=lambda _username, reasons: (
                        "unavailable" if "unavailable" in reasons.split(",") else None))
                for username, value in summary["unparsed_values"]:
                    logging.getLogger("core.catalog_cleanup").warning(
                        "Unparseable last_post_ts for %s: %r", username, value)
                print(f"Backup: {backup}")
                _report(summary, selected, streaks)
                if args.shortlist_report:
                    _shortlist_report(summary, selected)
                print(f"Updated: {count}")
            finally:
                db.close()
        else:
            with closing(connect_readonly(args.db)) as conn:
                rows = [dict(row) for row in conn.execute("SELECT * FROM channel_catalog")]
            summary = summarize(rows, now=datetime.now(UTC), network=network, aggregator=aggregators,
                                aggregator_allow=frozenset(onboard.aggregator_allow_channels),
                                dead_days=args.dead_days, spam_min=args.spam_min,
                                spam_min_posts=args.spam_min_posts,
                                no_jobs_min_posts=args.no_jobs_min_posts, with_posts=with_posts,
                                job_share_guard=args.job_share_guard,
                                job_share_min_posts=args.job_share_min_posts,
                                examples=args.examples)
            _report(summary, selected, streaks)
            if args.shortlist_report:
                _shortlist_report(summary, selected)
    except (sqlite3.Error, OSError, ValueError, ValidationError, yaml.YAMLError) as exc:
        print(f"Cleanup failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
