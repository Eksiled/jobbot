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


def fetch_preview(username, *, timeout=15):
    return _fetch_preview(username, timeout=timeout, opener=urlopen)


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
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--limit", type=int, help="максимум каналов")
    ap.add_argument("--delay-seconds", type=_delay_range, default=_delay_range("2,5"))
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "tgstat_pool" /
                    "discovery_preview.jsonl")
    args = ap.parse_args()
    if args.since is not None and args.source is None:
        ap.error("--since requires --source")
    if args.limit is not None and args.limit < 0:
        ap.error("--limit должен быть неотрицательным")
    logging.basicConfig(level=logging.WARNING)
    if args.usernames is not None:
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
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.out.parent,
                                         prefix=".preview_", suffix=".tmp", delete=False) as output:
            temp_path = Path(output.name)
            for index, username in enumerate(usernames):
                if index:
                    time.sleep(random.uniform(*args.delay_seconds))
                try:
                    html = fetch_preview(username)
                    posts = parse_preview_html(html) if html else []
                except Exception:
                    log.exception("@%s: ошибка обработки канала", username)
                    continue
                for post in posts:
                    output.write(json.dumps({**post, "channel_id": None}, ensure_ascii=False) + "\n")
                total += len(posts)
                print(f"@{username}: {len(posts)} постов")
        if total:
            os.replace(temp_path, args.out)
        else:
            log.warning("Посты не найдены; файл %s не изменён", args.out)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    print(f"Всего: {total} постов; файл: {args.out}")


if __name__ == "__main__":
    main()
