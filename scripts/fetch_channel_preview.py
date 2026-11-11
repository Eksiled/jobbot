#!/usr/bin/env python3
"""Собрать публичные превью каналов в JSONL для каталога."""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from core.config import DB_PATH  # noqa: E402
from core.db import connect_readonly  # noqa: E402
from part_tg_monitor.channel_preview import _views, parse_preview_html  # noqa: E402,F401
from part_tg_monitor.channel_preview import fetch_preview as _fetch_preview  # noqa: E402
from scripts.catalog_build import POOL_GLOB, collect_from_pools  # noqa: E402


class RateLimited(Exception):
    """The public preview endpoint returned HTTP 429."""


def fetch_preview(username, *, timeout=15):
    limited = False

    def opener(*args, **kwargs):
        nonlocal limited
        try:
            return urlopen(*args, **kwargs)
        except HTTPError as exc:
            if exc.code == 429:
                limited = True
            raise

    result = _fetch_preview(username, timeout=timeout, opener=opener)
    if limited:
        raise RateLimited()
    return result


log = logging.getLogger(__name__)


def _delay_range(value: str) -> tuple[float, float]:
    try:
        low, high = (float(part) for part in value.split(","))
        if not 0 <= low <= high < float("inf"):
            raise ValueError
        return low, high
    except ValueError as exc:
        raise argparse.ArgumentTypeError("ожидается диапазон MIN,MAX с 0 <= MIN <= MAX") from exc


def main() -> None:
    ap = argparse.ArgumentParser(description="Собрать публичные превью каналов")
    ap.add_argument("--usernames", help="имена каналов через запятую вместо выборки из БД")
    ap.add_argument("--source", help="catalog source; default uses discovery shortlist/keep")
    ap.add_argument("--since", help="first_seen lower bound (YYYY-MM-DD)")
    ap.add_argument("--unlabeled", action="store_true", help="каналы без метки и постов в пулах")
    ap.add_argument("--pools", default=POOL_GLOB, help="маска пулов JSONL")
    ap.add_argument("--backoff-base", type=float, default=60, help="базовая задержка при HTTP 429")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--limit", type=int, help="максимум каналов")
    ap.add_argument("--delay-seconds", type=_delay_range, default=_delay_range("2,5"))
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    if args.unlabeled and (args.usernames is not None or args.source is not None or args.since is not None):
        ap.error("--unlabeled несовместим с --usernames, --source и --since")
    if args.unlabeled and args.out is None:
        ap.error("--unlabeled требует --out")
    if args.unlabeled and args.out.exists():
        ap.error("--out уже существует")
    if args.backoff_base < 0 or args.backoff_base == float('inf') or args.backoff_base != args.backoff_base:
        ap.error("--backoff-base должен быть конечным неотрицательным числом")
    if args.out is None:
        args.out = ROOT / "data" / "tgstat_pool" / "discovery_preview.jsonl"
    if args.since is not None and args.source is None:
        ap.error("--since requires --source")
    if args.limit is not None and args.limit < 0:
        ap.error("--limit должен быть неотрицательным")
    logging.basicConfig(level=logging.WARNING)
    chats_skipped = 0
    if args.unlabeled:
        pools = collect_from_pools(args.pools)
        usernames = []
        with closing(connect_readonly(args.db)) as conn:
            for username, peer_type in conn.execute(
                "SELECT username, peer_type FROM channel_catalog WHERE direction IS NULL OR direction = ''"
            ):
                if not username:
                    continue
                if peer_type == 'chat':
                    chats_skipped += 1
                    continue
                if not pools.get(username.lstrip('@').lower(), {}).get('texts', []):
                    usernames.append(username.lstrip('@'))
    elif args.usernames is not None:
        usernames = [name.strip().lstrip("@") for name in args.usernames.split(",") if name.strip()]
    else:
        with closing(connect_readonly(args.db)) as conn:
            if args.source is None:
                sql = ("SELECT username FROM channel_catalog WHERE source='discovery' "
                       "AND tier IN ('shortlist','keep') AND spam_share IS NULL")
                params = []
            else:
                sql = "SELECT username FROM channel_catalog WHERE source=?"
                params = [args.source]
                if args.since:
                    sql += " AND first_seen >= ?"
                    params.append(args.since)
            usernames = [row[0] for row in conn.execute(sql, params) if row[0]]
    if args.limit is not None:
        usernames = usernames[:args.limit]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with_posts = without_preview = rate_limited = errors = 0
    temp_path = None
    result_path = args.out
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.out.parent,
                                         prefix=".preview_", suffix=".tmp", delete=False) as output:
            temp_path = Path(output.name)
            for index, username in enumerate(usernames):
                if index:
                    time.sleep(random.uniform(*args.delay_seconds))
                try:
                    exhausted = False
                    for attempt in range(4 if args.unlabeled else 1):
                        try:
                            html = fetch_preview(username)
                            break
                        except RateLimited:
                            if not args.unlabeled:
                                html = None
                                break
                            if attempt == 3:
                                rate_limited += 1
                                exhausted = True
                                break
                            time.sleep(args.backoff_base * (2 ** attempt))
                    if exhausted:
                        continue
                    posts = parse_preview_html(html) if html else []
                except Exception:
                    errors += 1
                    log.exception("@%s: ошибка обработки канала", username)
                    continue
                if posts:
                    with_posts += 1
                else:
                    without_preview += 1
                for post in posts:
                    output.write(json.dumps({**post, "channel_id": None}, ensure_ascii=False) + "\n")
                total += len(posts)
                print(f"@{username}: {len(posts)} постов")
        if total:
            if args.unlabeled:
                try:
                    os.link(temp_path, args.out)
                except FileExistsError:
                    log.error("Output file already exists: %s", args.out)
                    while True:
                        partial_path = args.out.with_name(f"{args.out.name}.{time.time_ns()}.partial")
                        try:
                            os.link(temp_path, partial_path)
                            break
                        except FileExistsError:
                            continue
                    print(f"Collected data preserved in: {partial_path}")
                    result_path = partial_path
            else:
                os.replace(temp_path, args.out)
        else:
            log.warning("Посты не найдены; файл %s не изменён", args.out)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    print(f"Всего: {total} постов; файл: {result_path}")
    if args.unlabeled:
        print(f"каналов выбрано: {len(usernames)}; с постами: {with_posts}; без превью: {without_preview}; "
              f"ограничено по частоте: {rate_limited}; ошибок: {errors}; чаты пропущены: {chats_skipped}; "
              f"постов записано: {total}")


if __name__ == "__main__":
    main()
