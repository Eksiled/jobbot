"""Public Telegram channel preview parsing and fetching."""
from __future__ import annotations

import http.client
import logging
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.request import Request, urlopen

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
        self.reply_depth = 0
        self.views_depth = 0
        self.text_parts: list[str] = []
        self.views_parts: list[str] = []
        self.keyboard_depth = 0
        self.anchor = None
        self.anchor_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if self.post is None and attr.get("data-post"):
            post_id = attr["data-post"]
            self.post = {"id": post_id, "link": "t.me/" + post_id,
                         "text": "", "date": None, "views": None, "links": [], "buttons": []}
            self.depth = 1
            self.text_parts = []
            self.views_parts = []
            return
        if self.post is None:
            return
        if tag not in _VOID:
            self.depth += 1
        classes = (attr.get("class") or "").split()
        if tag not in _VOID and "tgme_widget_message_reply" in classes and not self.reply_depth:
            self.reply_depth = self.depth
        if self.reply_depth:
            return
        if "tgme_widget_message_inline_keyboard" in classes:
            self.keyboard_depth = self.depth
        if tag == "div" and "tgme_widget_message_text" in classes:
            self.text_depth = self.depth
        elif tag == "br" and self.text_depth:
            self.text_parts.append("\n")
        if tag == "a" and attr.get("href"):
            target = ("links" if self.text_depth else
                      "buttons" if self.keyboard_depth or "tgme_widget_message_inline_button" in classes else None)
            if target:
                self.anchor = {"url": attr["href"], "text": ""}
                self.post[target].append(self.anchor)
                self.anchor_depth = self.depth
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
        if self.reply_depth:
            return
        if self.anchor is not None:
            self.anchor["text"] += data
        if self.text_depth:
            self.text_parts.append(data)
        if self.views_depth:
            self.views_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.post is None or tag in _VOID:
            return
        if self.reply_depth:
            if self.depth == self.reply_depth:
                self.reply_depth = 0
            self.depth -= 1
            return
        if self.depth == self.anchor_depth:
            self.anchor = None
            self.anchor_depth = 0
        if self.depth == self.keyboard_depth:
            self.keyboard_depth = 0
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


def fetch_preview(username: str, *, timeout: int = 15, opener=None) -> str | None:
    """Получить публичную страницу без авторизации; при ошибке вернуть None."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", username):
        log.warning("Некорректное имя канала: %r", username)
        return None
    request = Request(f"https://t.me/s/{username}", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with (opener or urlopen)(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            return response.read().decode("utf-8").strip() or None
    except (URLError, http.client.HTTPException, TimeoutError, OSError, UnicodeError, ValueError) as exc:
        log.warning("@%s: ошибка загрузки: %s", username, exc)
        return None


