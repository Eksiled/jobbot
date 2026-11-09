#!/usr/bin/env python3
"""Собрать публичные превью каналов в JSONL для каталога."""
from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

from core.config import DB_PATH  # noqa: E402
from core.db import connect_readonly  # noqa: E402

log = logging.getLogger(__name__)
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def _views(value: str) -> int | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KM]?)\s*", value, re.I)
    if not match:
        return None
    try:
        return round(float(match.group(1)) * {"": 1, "K": 1000, "M": 1000000}[match.group(2).upper()])
    except (ValueError, OverflowError):
        return None


class _PreviewParser(HTMLParser):
    """Извлечь поля внутри каждого блока, включая сообщения без текста."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict] = []
        self.post: dict | None = None
        self.depth = 0
        self.text_depth = 0
        self.views_depth = 0
        self.text_parts: list[str] = []
        self.views_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if self.post is None and attr.get("data-post"):
            post_id = attr["data-post"]
            self.post = {"id": post_id, "link": "t.me/" + post_id,
                         "text": "", "date": None, "views": None}
            self.depth = 1
            self.text_parts = []
            self.views_parts = []
            return
        if self.post is None:
            return
        if tag not in _VOID:
            self.depth += 1
        classes = (attr.get("class") or "").split()
        if tag == "div" and "tgme_widget_message_text" in classes:
            self.text_depth = self.depth
        elif tag == "br" and self.text_depth:
            self.text_parts.append("\n")
        if tag == "span" and "tgme_widget_message_views" in classes:
            self.views_depth = self.depth
        if tag == "time" and attr.get("datetime") and self.post["date"] is None:
            try:
                date = datetime.fromisoformat(attr["datetime"])
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                self.post["date"] = int(date.timestamp())
            except (ValueError, OverflowError, OSError):
                pass

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.text_depth:
            self.text_parts.append(data)
        if self.views_depth:
            self.views_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.post is None or tag in _VOID:
            return
        if self.depth == self.text_depth:
            self.text_depth = 0
        if self.depth == self.views_depth:
            self.post["views"] = _views("".join(self.views_parts))
            self.views_depth = 0
        self.depth -= 1
        if self.depth == 0:
            self.post["text"] = "".join(self.text_parts).strip()
            self.posts.append(self.post)
            self.post = None


def parse_preview_html(html: str) -> list[dict]:
    """Разобрать сообщения; посты без текстового блока сохраняются с пустым текстом."""
    parser = _PreviewParser()
    parser.feed(html)
    parser.close()
    return parser.posts


def fetch_preview(username: str, *, timeout: int = 15) -> str | None:
    """Получить публичную страницу без авторизации; при ошибке вернуть None."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", username):
        log.warning("Некорректное имя канала: %r", username)
        return None
    request = Request(f"https://t.me/s/{username}", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            return response.read().decode("utf-8").strip() or None
    except (URLError, http.client.HTTPException, TimeoutError, OSError, UnicodeError, ValueError) as exc:
        log.warning("@%s: ошибка загрузки: %s", username, exc)
        return None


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
