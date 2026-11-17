"""B100 (#258): имя кандидата не должно стоять в начале письма («Здравствуйте, Виктор Сафонов, Recruitment Lead…»).

Чистая функция без I/O: имя берётся из профиля (не хардкод), совпадение — по границе слова (класс A), с учётом падежных
окончаний («Сафонова»). Подпись с контактами ставит код, имя в тексте письма модели не нужно.
"""
from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n+")
_MIN_TOKEN = 3          # «Ли», «Ян» — слишком короткие для надёжного совпадения по слову
_OPENING_SENTENCES = 2  # приветствие («Здравствуйте!») + первая содержательная фраза


def name_tokens(name: str) -> list[str]:
    """Слова имени/фамилии из профиля (≥3 букв), без регистра."""
    return [t.casefold() for t in re.split(r"[\s\-–—,.]+", name or "") if len(t) >= _MIN_TOKEN and t.isalpha()]


def opening_of(text: str) -> str:
    """Начало письма: первые две фразы (приветствие и первая фраза по делу)."""
    parts = [p for p in _SENTENCE_END.split((text or "").strip()) if p.strip()]
    return " ".join(parts[:_OPENING_SENTENCES])


def name_in_opening(text: str, name: str) -> list[str]:
    """Слова имени кандидата, найденные в начале письма (целым словом, допускается падежное окончание до 2 букв)."""
    opening = opening_of(text).casefold()
    return [t for t in name_tokens(name) if re.search(rf"(?<!\w){re.escape(t)}\w{{0,2}}(?!\w)", opening)]
