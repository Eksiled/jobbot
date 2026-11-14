"""Store pool post samples in channel_catalog.sample_posts (no LLM, no Telegram).

Default pools: every folder the project writes post texts to (`ALL_POOL_GLOBS`:
data/tgstat_pool, data/tg_hashtag_pool, data/hr_chats_probe); a missing folder is
simply no files. Default is a dry run on a read-only connection. `--apply` backs up the database
first (data/backups/db.sqlite.<ts>.pre_catalog_samples) and writes nothing if the
backup fails.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.catalog_labels import sample_posts  # noqa: E402
from core.config import DB_PATH  # noqa: E402
from core.db import DB, connect_readonly  # noqa: E402
from scripts.catalog_build import ALL_POOL_GLOBS, collect_from_pools  # noqa: E402

log = logging.getLogger(__name__)


def _backup(path: str) -> Path:
    source_path = Path(path)
    folder = source_path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"db.sqlite.{datetime.now():%Y%m%d-%H%M%S}.pre_catalog_samples"
    created = False
    try:
        with target.open("xb"):
            created = True
        with closing(connect_readonly(source_path)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target


def collect_samples(patterns: list[str], usernames: list[str]) -> dict[str, list[str]]:
    """Samples per catalog username from all pool globs; usernames without posts are omitted."""
    pools: dict[str, dict] = {}
    for pattern in patterns:
        for name, agg in collect_from_pools(pattern).items():
            merged = pools.setdefault(name, {"posts": [], "texts": []})
            merged["posts"].extend(agg.get("posts", []))
            merged["texts"].extend(agg.get("texts", []))
    result = {}
    for name in usernames:
        samples = sample_posts(pools.get(name, {}))
        if samples:
            result[name] = samples
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--pools", action="append",
                        help="pool glob, repeatable (default: all pool folders: "
                             + ", ".join(ALL_POOL_GLOBS) + ")")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    patterns = args.pools or list(ALL_POOL_GLOBS)
    try:
        with closing(connect_readonly(args.db)) as conn:
            usernames = [row[0] for row in conn.execute(
                "SELECT username FROM channel_catalog WHERE status <> 'rejected' ORDER BY username")]
    except sqlite3.Error as exc:
        log.error("Cannot read catalog: %s", exc)
        return 2
    samples = collect_samples(patterns, usernames)
    print(f"{'' if args.apply else 'Dry run: '}catalog rows: {len(usernames)}; "
          f"with samples: {len(samples)}; without samples: {len(usernames) - len(samples)}")
    if not args.apply:
        return 0
    try:
        target = _backup(args.db)
    except Exception as exc:
        log.error("Cannot back up database: %s", exc)
        return 2
    db = DB(args.db)
    try:
        updated = db.set_catalog_samples(samples)
    finally:
        db.close()
    print(f"Backup: {target}; updated: {updated}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
