"""Письмо как набор кусков с автором (#185): чистые типы без I/O.

Кусок — абзац с пометкой, кто его написал: `code` (приветствие, завершение, формат, контакт, кодовые фразы) или `llm`
(зацепка, «почему подхожу», ответы на вопросы). Письмо хранится JSON-ом, чтобы обучение на правках (#115) смотрело только
на куски `llm`. Сбой разбора JSON — `None` (класс B), не исключение.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal, get_args

PieceKind = Literal["greeting", "hook", "why_me", "answers", "code_phrase", "format", "closing", "contact"]
Author = Literal["code", "llm"]
Language = Literal["ru", "en"]
Platform = Literal["hh", "tg"]

_KINDS = frozenset(get_args(PieceKind))


@dataclass(frozen=True)
class Piece:
    kind: PieceKind
    text: str
    author: Author


@dataclass(frozen=True)
class Letter:
    pieces: tuple[Piece, ...]
    language: Language
    platform: Platform


def render(letter: Letter) -> str:
    """Текст письма: абзацы через пустую строку, пустые (и из одних пробелов) куски пропускаются."""
    return "\n\n".join(piece.text.strip() for piece in letter.pieces if piece.text and piece.text.strip())


def letter_length(text: str) -> int:
    """Длина в знаках БЕЗ переводов строк (решение владельца 16.11): абзацные разрывы в лимит не входят."""
    return len((text or "").replace("\r", "").replace("\n", ""))


def letter_to_json(letter: Letter) -> str:
    return json.dumps(
        {"language": letter.language, "platform": letter.platform,
         "pieces": [{"kind": p.kind, "text": p.text, "author": p.author} for p in letter.pieces]},
        ensure_ascii=False)


def letter_from_json(raw: str | None) -> Letter | None:
    """Обратно из JSON. Битый/неполный/чужой JSON — `None` (не вердикт «письма нет», а сбой чтения)."""
    try:
        data = json.loads(raw or "")
        language, platform = data["language"], data["platform"]
        if language not in ("ru", "en") or platform not in ("hh", "tg") or not isinstance(data["pieces"], list):
            return None
        pieces = []
        for item in data["pieces"]:
            kind, text, author = item["kind"], item["text"], item["author"]
            if kind not in _KINDS or author not in ("code", "llm") or not isinstance(text, str):
                return None
            pieces.append(Piece(kind, text, author))
        return Letter(tuple(pieces), language, platform)
    except (ValueError, KeyError, TypeError):
        return None
