"""Порядок концовки письма (#254): строки формата/локации идут ПЕРЕД финальным призывом, а не после него.

Чистый домен: без I/O и нейросети. Нейросеть иногда ставит строку «Рассматриваю удалённую работу.» / «Нахожусь в …»
после закрытия («Если профиль подходит, давайте созвонимся»); код возвращает её на место детерминированно.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

# Строки, которые правило промпта (`_format_location_rule` в core/text_gen.py) диктует модели дословно.
FORMAT_LINE_PATTERNS: tuple[str, ...] = (
    r"^Рассматриваю\s+удал[её]нн\w+",
    r"^Нахожусь\s+в\s+\S",
)


def move_format_before_closing(text: str, patterns: Sequence[str] = FORMAT_LINE_PATTERNS) -> str:
    """Если строки формата/локации стоят В КОНЦЕ письма после другой строки (закрытия) — переносит их перед ней.

    Закрытие = последняя строка тела письма, не являющаяся строкой формата. Ничего не нашлось (или перенос не нужен,
    или закрытие — единственная строка) — текст возвращается как есть."""
    if not text or not patterns:
        return text
    regexes = [re.compile(p, re.IGNORECASE) for p in patterns]
    lines = text.rstrip().split("\n")
    end = len(lines)
    format_lines: list[str] = []
    while end > 0:
        line = lines[end - 1].strip()
        if not line:
            end -= 1
        elif any(r.search(line) for r in regexes):
            format_lines.insert(0, line)
            end -= 1
        else:
            break
    if not format_lines or end <= 1:
        return text
    closing = lines[end - 1].strip()
    head = "\n".join(lines[:end - 1]).rstrip("\n")
    return head + "\n\n" + "\n".join(format_lines) + "\n\n" + closing
